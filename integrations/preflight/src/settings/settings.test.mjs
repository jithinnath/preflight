import assert from 'node:assert/strict';
import { test } from 'node:test';
import { candidateFields, needsConsent, requestSettings, savePayload } from './settings.mjs';

const pat = 'github_pat_fixture_only_synthetic_credential';
const candidate = { owner: 'octocat', repo: 'example', pat };
const settings = {
  revision: 'a'.repeat(64),
  consent_policy: 'jira-project-repository-analysis-v1',
  project_id: '10001',
  repository: { owner: 'Octocat', repo: 'Example' },
};

test('validates names and fine-grained credentials before invocation', () => {
  assert.deepEqual(candidateFields(' octocat ', 'example', pat), candidate);
  for (const [owner, repo, token] of [
    ['https://github.com', 'example', pat],
    ['octocat', '..', pat],
    ['octocat', 'other/example', pat],
    ['octocat', pat, pat],
    ['octocat', 'example', 'ghp_synthetic'],
  ]) {
    assert.throws(() => candidateFields(owner, repo, token), (error) => !error.message.includes(pat));
  }
});

test('requires explicit consent for initial setup and replacement, and preserves it for rotation', () => {
  assert.equal(needsConsent(settings.repository, 'octocat', 'example'), false);
  assert.equal(needsConsent(null, 'octocat', 'example'), true);
  assert.throws(() => savePayload({ ...settings, repository: null }, candidate, false), /consent/);
  assert.throws(() => savePayload(settings, { ...candidate, repo: 'different' }, false), /consent/);
  assert.deepEqual(savePayload(settings, candidate, false), { ...candidate, revision: settings.revision });
  assert.deepEqual(savePayload(settings, { ...candidate, repo: 'different' }, true), {
    ...candidate, repo: 'different', revision: settings.revision, accepted_policy: settings.consent_policy,
  });
});

test('sends credentials in a remote JSON body and leaves Jira identity to Forge', async () => {
  const invoke = async (request) => {
    assert.deepEqual(request, {
      path: '/forge/repository/save', method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: { ...candidate, revision: settings.revision },
    });
    return { status: 200, body: { ok: true } };
  };
  assert.deepEqual(await requestSettings(invoke, 'save', savePayload(settings, candidate, false)), { ok: true });
  assert.deepEqual(await requestSettings(async (request) => {
    assert.deepEqual(request, { path: '/forge/repository/status', method: 'GET' });
    return { status: 200, body: settings };
  }, 'status'), settings);
});

test('surfaces settings conflicts and hides thrown bridge diagnostics', async () => {
  await assert.rejects(
    requestSettings(async () => ({ status: 409, body: { detail: 'Project settings changed. Refresh and try again.' } }), 'disconnect'),
    /Refresh and try again/,
  );
  await assert.rejects(
    requestSettings(async () => { throw new Error(pat); }, 'test', candidate),
    (error) => !error.message.includes(pat) && error.message.includes('could not reach'),
  );
});
