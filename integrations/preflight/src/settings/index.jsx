import React, { useEffect, useRef, useState } from 'react';
import ForgeReconciler, {
  Button, Checkbox, Heading, HelperMessage, Inline, Label, Link, LoadingButton, Lozenge,
  Modal, ModalBody, ModalFooter, ModalHeader, ModalTitle, ModalTransition, SectionMessage,
  Spinner, Stack, Text, Textfield, useProductContext,
} from '@forge/react';
import { invokeRemote } from '@forge/bridge';
import { candidateFields, needsConsent, requestSettings, savePayload } from './settings.mjs';

const PAT_GUIDE = 'https://docs.github.com/en/authentication/keeping-your-account-and-data-secure/managing-your-personal-access-tokens#creating-a-fine-grained-personal-access-token';

function Consent({ accepted, disabled, onChange }) {
  return (
    <Stack space="space.100">
      <Heading size="small">Administrator consent</Heading>
      <Text>
        Jira users who can view an issue in this project can receive analysis derived from the
        connected repository without their own GitHub credentials. PreFlight sends relevant
        repository content and issue requirements through the configured model gateway. In the
        OpenRouter configuration, LiteLLM sends those requests to OpenRouter and its selected
        model provider. Retention depends on the service and endpoint settings.
      </Text>
      <Text>
        Analysis may be posted to Jira and remain visible according to Jira permissions.
        Withdrawing consent blocks subsequent PreFlight access and leaves previously posted
        content in Jira.
      </Text>
      <Checkbox
        label="I authorize PreFlight to use this repository for analysis in this Jira project."
        isChecked={accepted}
        isDisabled={disabled}
        onChange={(event) => onChange(event.target.checked)}
      />
    </Stack>
  );
}

function SettingsPage({ project }) {
  const [settings, setSettings] = useState(null);
  const [owner, setOwner] = useState('');
  const [repo, setRepo] = useState('');
  const [pat, setPat] = useState('');
  const [acceptNew, setAcceptNew] = useState(false);
  const [acceptExisting, setAcceptExisting] = useState(false);
  const [disconnectOpen, setDisconnectOpen] = useState(false);
  const [pending, setPending] = useState('status');
  const [message, setMessage] = useState(null);
  const busy = useRef(false);

  function load(next) {
    setSettings(next);
    setOwner(next.repository?.owner ?? '');
    setRepo(next.repository?.repo ?? '');
    setPat('');
    setAcceptNew(false);
    setAcceptExisting(false);
  }

  async function refresh() {
    const next = await requestSettings(invokeRemote, 'status');
    if (next.project_id !== String(project.id)) {
      throw new Error('Reopen PreFlight in the Jira project you want to configure.');
    }
    return next;
  }

  useEffect(() => {
    let mounted = true;
    refresh().then((next) => {
      if (mounted) load(next);
    }).catch((error) => {
      if (mounted) setMessage({ appearance: 'error', text: error.message });
    }).finally(() => {
      if (mounted) setPending(null);
    });
    return () => { mounted = false; };
  }, []);

  async function run(operation, makeBody, success) {
    if (busy.current) return;
    busy.current = true;
    setPending(operation);
    setMessage(null);
    let updated = false;
    try {
      if (operation === 'status') {
        load(await refresh());
        return;
      }
      await requestSettings(invokeRemote, operation, makeBody());
      if (operation !== 'test') {
        updated = true;
        setPat('');
        setAcceptNew(false);
        setAcceptExisting(false);
        load(await refresh());
      }
      setMessage({ appearance: 'success', text: success });
    } catch (error) {
      if (updated) setSettings(null);
      setMessage({
        appearance: 'error',
        text: updated ? 'The change was saved. Refresh to load the current settings.' : error.message,
      });
    } finally {
      setPending(null);
      busy.current = false;
    }
  }

  function edit(setValue, value) {
    setValue(value);
    setAcceptNew(false);
    setMessage(null);
  }

  if (!settings && pending === 'status') {
    return <Inline space="space.100"><Spinner /><Text>Loading repository settings…</Text></Inline>;
  }

  const repository = settings?.repository;
  const consent = settings?.consent;
  const replacing = needsConsent(repository, owner, repo);
  const disabled = pending !== null;

  return (
    <Stack space="space.300">
      <Inline space="space.150" alignBlock="center">
        <Text>Project {project.key ?? project.id}</Text>
        {settings && (
          <Lozenge appearance={consent ? 'success' : repository ? 'moved' : 'default'}>
            {consent ? 'Active' : repository ? 'Consent required' : 'Disconnected'}
          </Lozenge>
        )}
      </Inline>
      {message && <SectionMessage appearance={message.appearance}><Text>{message.text}</Text></SectionMessage>}
      {settings && (
        <Stack space="space.300">
          {repository && (
            <Stack space="space.150">
              <Text>Connected repository {repository.owner}/{repository.repo}</Text>
              {consent ? (
                <Inline space="space.100">
                  <LoadingButton
                    isLoading={pending === 'withdraw'}
                    isDisabled={disabled}
                    onClick={() => run('withdraw', () => ({
                      revision: settings.revision, consent_id: consent.id,
                    }), 'Consent withdrawn. New requests for repository analysis are blocked.')}
                  >Withdraw consent</LoadingButton>
                  <Button isDisabled={disabled} onClick={() => setDisconnectOpen(true)}>
                    Disconnect repository
                  </Button>
                </Inline>
              ) : (
                <Stack space="space.150">
                  <Consent accepted={acceptExisting} disabled={disabled} onChange={setAcceptExisting} />
                  <Inline space="space.100">
                    <LoadingButton
                      isLoading={pending === 'grant'}
                      isDisabled={disabled || !acceptExisting}
                      onClick={() => run('grant', () => ({
                        revision: settings.revision, accepted_policy: settings.consent_policy,
                      }), 'Consent granted. Repository analysis is active.')}
                    >Grant consent</LoadingButton>
                    <Button isDisabled={disabled} onClick={() => setDisconnectOpen(true)}>
                      Disconnect repository
                    </Button>
                  </Inline>
                </Stack>
              )}
            </Stack>
          )}
          <Stack space="space.150">
            <Heading size="medium">{repository ? 'Update repository or rotate PAT' : 'Connect GitHub'}</Heading>
            <Stack space="space.050">
              <Label labelFor="github-owner">GitHub owner</Label>
              <Textfield id="github-owner" name="owner" value={owner} maxLength={39}
                isDisabled={disabled} onChange={(event) => edit(setOwner, event.target.value)} />
            </Stack>
            <Stack space="space.050">
              <Label labelFor="github-repo">Repository name</Label>
              <Textfield id="github-repo" name="repo" value={repo} maxLength={100}
                isDisabled={disabled} onChange={(event) => edit(setRepo, event.target.value)} />
            </Stack>
            <Stack space="space.050">
              <Label labelFor="github-pat">Fine-grained GitHub PAT</Label>
              <Textfield id="github-pat" name="pat" type="password" value={pat}
                maxLength={266} isDisabled={disabled} onChange={(event) => {
                  setPat(event.target.value);
                  setMessage(null);
                }} />
              <HelperMessage>
                Select only this repository when creating the token. Give it Contents read-only
                access and Metadata read-only access. Use a repository with a default branch.
              </HelperMessage>
              <Text><Link href={PAT_GUIDE} openNewTab>Create a fine-grained PAT</Link></Text>
            </Stack>
            {replacing && <Consent accepted={acceptNew} disabled={disabled} onChange={setAcceptNew} />}
            <Inline space="space.100">
              <LoadingButton
                isLoading={pending === 'test'}
                isDisabled={disabled}
                onClick={() => run('test', () => candidateFields(owner, repo, pat),
                  'Repository reads and search succeeded. Check your token permissions in GitHub.')}
              >Test connection</LoadingButton>
              <LoadingButton
                appearance="primary"
                isLoading={pending === 'save'}
                isDisabled={disabled || (replacing && !acceptNew)}
                onClick={() => run('save', () => savePayload(settings, candidateFields(owner, repo, pat), acceptNew),
                  replacing ? 'Repository connected and consent recorded.' : 'Repository credential rotated.')}
              >{replacing ? 'Save connection' : 'Rotate PAT'}</LoadingButton>
            </Inline>
          </Stack>
          <ModalTransition>
            {disconnectOpen && (
              <Modal onClose={() => setDisconnectOpen(false)}>
                <ModalHeader><ModalTitle appearance="danger">Disconnect repository?</ModalTitle></ModalHeader>
                <ModalBody>
                  <Text>PreFlight will stop serving analysis from this connection. Published Jira content stays visible.</Text>
                </ModalBody>
                <ModalFooter>
                  <Button onClick={() => setDisconnectOpen(false)}>Cancel</Button>
                  <Button appearance="danger" onClick={() => {
                    setDisconnectOpen(false);
                    run('disconnect', () => ({ revision: settings.revision }), 'Repository disconnected.');
                  }}>Disconnect</Button>
                </ModalFooter>
              </Modal>
            )}
          </ModalTransition>
        </Stack>
      )}
      <Inline>
        <Button appearance="subtle" isDisabled={disabled} onClick={() => run('status')}>Refresh settings</Button>
      </Inline>
    </Stack>
  );
}

function App() {
  const context = useProductContext();
  if (!context) return <Spinner />;
  const project = context.extension?.project;
  if (!project?.id) {
    return <SectionMessage appearance="error"><Text>Open PreFlight from Jira project settings.</Text></SectionMessage>;
  }
  return <SettingsPage key={project.id} project={project} />;
}

ForgeReconciler.render(<App />);
