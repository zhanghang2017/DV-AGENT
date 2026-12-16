import assert from 'node:assert/strict';
import test from 'node:test';
import { CertificatePolicy, isCertificateError } from '../dist/desktop/certificate-policy.js';
import { Tabs } from '../dist/desktop/tabs.js';

test('isCertificateError distinguishes TLS certificate errors from network errors', () => {
  assert.equal(isCertificateError(-200, 'ERR_CERT_COMMON_NAME_INVALID'), true);
  assert.equal(isCertificateError(-202, 'ERR_CERT_AUTHORITY_INVALID'), true);
  assert.equal(isCertificateError(0, 'net::ERR_CERT_DATE_INVALID'), true);
  assert.equal(isCertificateError(-102, 'ERR_CONNECTION_REFUSED'), false);
  assert.equal(isCertificateError(-105, 'ERR_NAME_NOT_RESOLVED'), false);
});

test('CertificatePolicy isolates bypasses by session and certificate fingerprint', () => {
  const policy = new CertificatePolicy();
  const sessionA = { partition: 'persist:profile-a' };
  const sessionB = { partition: 'incognito-1' };
  const url = 'https://192.168.1.50:8443/dashboard';

  const first = policy.handleCertificateError(
    { id: 101, session: sessionA },
    url,
    'net::ERR_CERT_AUTHORITY_INVALID',
    {
      subjectName: '192.168.1.50',
      issuerName: 'Self-Signed Root',
      validExpiry: 1900000000,
      fingerprint: 'sha256/fp-1',
    },
  );
  assert.equal(first.allow, false);

  const consumed = policy.consumePendingError(101, url, -202, 'ERR_CERT_AUTHORITY_INVALID');
  assert.ok(consumed);
  assert.equal(consumed.host, '192.168.1.50:8443');
  assert.equal(consumed.issuerName, 'Self-Signed Root');
  assert.equal(consumed.fingerprint, 'sha256/fp-1');

  assert.equal(policy.allow(sessionA, url, 'sha256/fp-1'), true);

  // Same session + same origin + same fingerprint => allowed
  assert.equal(
    policy.handleCertificateError(
      { id: 101, session: sessionA },
      'https://192.168.1.50:8443/other',
      'net::ERR_CERT_AUTHORITY_INVALID',
      { fingerprint: 'sha256/fp-1' },
    ).allow,
    true,
  );

  // Different session (e.g. incognito or another profile) => still blocked
  assert.equal(
    policy.handleCertificateError(
      { id: 102, session: sessionB },
      url,
      'net::ERR_CERT_AUTHORITY_INVALID',
      { fingerprint: 'sha256/fp-1' },
    ).allow,
    false,
  );

  // Same session + changed certificate fingerprint => blocked again
  assert.equal(
    policy.handleCertificateError(
      { id: 101, session: sessionA },
      url,
      'net::ERR_CERT_AUTHORITY_INVALID',
      { fingerprint: 'sha256/fp-2' },
    ).allow,
    false,
  );
});

test('Tabs proceedUnsafe grants session bypass and reloads target URL, backToSafety resets or goes back', async () => {
  const policy = new CertificatePolicy();
  const sess = { partition: 'persist:browser' };
  const loadedUrls = [];
  let goBackCalls = 0;
  let canBack = false;

  const win = {
    isDestroyed: () => false,
    getContentSize: () => [1200, 800],
    contentView: { removeChildView: () => {} },
    webContents: { send: () => {}, focus: () => {} },
  };
  const store = { tabs: { urls: [], active: 0 }, save: async () => {} };
  const tabs = new Tabs(
    win,
    store,
    () => {},
    () => {},
    () => {},
    () => {},
    () => {},
    () => {},
    () => {},
    undefined,
    () => 'persist:browser',
    () => {},
    () => {},
    policy,
  );

  const wc = {
    id: 77,
    session: sess,
    isDestroyed: () => false,
    isLoading: () => false,
    navigationHistory: {
      canGoBack: () => canBack,
      canGoForward: () => false,
      goBack: () => { goBackCalls++; },
    },
    loadURL: async (u) => { loadedUrls.push(u); },
    close: () => {},
  };

  tabs.items.push({
    id: 'tab-1',
    view: { setBounds: () => {}, setVisible: () => {}, webContents: wc },
    title: '不安全站点',
    url: 'https://self-signed.local:8443/app',
    favicon: '',
    revision: 1,
    error: '您的连接不是私密连接 (ERR_CERT_AUTHORITY_INVALID)',
    certError: {
      url: 'https://self-signed.local:8443/app',
      host: 'self-signed.local:8443',
      code: -202,
      description: 'ERR_CERT_AUTHORITY_INVALID',
      error: 'ERR_CERT_AUTHORITY_INVALID',
      subjectName: 'self-signed.local',
      issuerName: 'Local CA',
      validExpiry: 1900000000,
      fingerprint: 'sha256/abc',
    },
    insecure: false,
  });
  tabs.active = 'tab-1';

  await tabs.proceedUnsafe('tab-1');
  assert.deepEqual(loadedUrls, ['https://self-signed.local:8443/app']);
  assert.equal(policy.isAllowed(sess, 'https://self-signed.local:8443/app', 'sha256/abc'), true);
  assert.equal(tabs.items[0].certError, null);
  assert.equal(tabs.items[0].error, '');

  // Test backToSafety without history => resets to new-tab state
  tabs.items[0].certError = {
    url: 'https://expired.local/',
    host: 'expired.local',
    code: -201,
    description: 'ERR_CERT_DATE_INVALID',
    error: 'ERR_CERT_DATE_INVALID',
    subjectName: '',
    issuerName: '',
    validExpiry: 0,
    fingerprint: '',
  };
  tabs.items[0].error = '您的连接不是私密连接 (ERR_CERT_DATE_INVALID)';
  tabs.backToSafety('tab-1');
  assert.equal(tabs.items[0].url, '');
  assert.equal(tabs.items[0].certError, null);
  assert.equal(tabs.items[0].error, '');

  // Test backToSafety with history => calls goBack()
  canBack = true;
  tabs.items[0].url = 'https://expired.local/';
  tabs.backToSafety('tab-1');
  assert.equal(goBackCalls, 1);
});
