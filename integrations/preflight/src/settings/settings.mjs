const settingsPath = '/forge/repository';
const remoteError = 'PreFlight could not reach the settings service. Try again.';

export function candidateFields(owner, repo, pat) {
  const candidate = { owner: owner.trim(), repo: repo.trim(), pat: pat.trim() };
  if (!/^[a-z0-9](?:[a-z0-9-]{0,37}[a-z0-9])?$/i.test(candidate.owner)
    || !/^[a-z0-9_.-]{1,100}$/i.test(candidate.repo)
    || ['.', '..'].includes(candidate.repo)
    || /^github_pat_/i.test(candidate.repo)) {
    throw new Error('Enter a valid GitHub owner and repository name.');
  }
  if (!/^github_pat_[A-Za-z0-9_]{20,255}$/.test(candidate.pat)) {
    throw new Error('Enter a fine-grained GitHub PAT beginning with github_pat_.');
  }
  return candidate;
}

export function needsConsent(repository, owner, repo) {
  return !repository
    || repository.owner.toLowerCase() !== owner.trim().toLowerCase()
    || repository.repo.toLowerCase() !== repo.trim().toLowerCase();
}

export function savePayload(settings, candidate, accepted) {
  if (needsConsent(settings.repository, candidate.owner, candidate.repo) && !accepted) {
    throw new Error('Accept the consent policy to connect this repository.');
  }
  return {
    ...candidate,
    revision: settings.revision,
    ...(accepted ? { accepted_policy: settings.consent_policy } : {}),
  };
}

export async function requestSettings(invokeRemote, operation, body) {
  let response;
  try {
    response = await invokeRemote({
      path: `${settingsPath}/${operation}`,
      method: operation === 'status' ? 'GET' : 'POST',
      ...(body ? { headers: { 'Content-Type': 'application/json' }, body } : {}),
    });
  } catch {
    throw new Error(remoteError);
  }
  if (response?.status === 200 && response.body) {
    return response.body;
  }
  if ([403, 409, 422, 503, 504].includes(response?.status)
    && typeof response.body?.detail === 'string') {
    throw new Error(response.body.detail);
  }
  throw new Error(remoteError);
}
