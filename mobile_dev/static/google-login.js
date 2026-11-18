/* Google handles account credentials; only the opaque app session stays in a cookie. */
function loginDestination() {
  try {
    const target = new URL(new URLSearchParams(location.search).get('next') || '/', location.origin);
    return target.origin === location.origin && (['/', '/admin'].includes(target.pathname) || /^\/recordings\/(?:session\/)?[a-f0-9]{32}$/.test(target.pathname))
      ? target.pathname + target.hash : '/';
  } catch { return '/'; }
}
(async () => {
  const section = document.getElementById('google-login');
  try {
    const existing = await fetch('/api/preview-state');
    if (existing.ok) { location.replace(loginDestination()); return; }
    if (existing.status !== 401) throw new Error('Sign-in is temporarily unavailable. Reload to retry.');
    section.hidden = false;
    const response = await fetch('/auth/google/start');
    if (!response.ok) throw new Error('Google sign-in is temporarily unavailable. Reload to retry.');
    const config = await response.json();
    const script = document.createElement('script');
    script.src = 'https://accounts.google.com/gsi/client';
    script.async = true;
    await new Promise((resolve, reject) => {
      script.onload = resolve;
      script.onerror = () => reject(new Error('Could not load Google sign-in. Reload to retry.'));
      document.head.appendChild(script);
    });
    google.accounts.id.initialize({
      client_id: config.client_id, nonce: config.nonce, hd: config.domain,
      callback: async result => {
        try {
          const login = await fetch('/auth/google/login', {
            method: 'POST', headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({credential: result.credential, nonce: config.nonce}),
          });
          if (!login.ok) throw new Error('Work-account sign-in failed. Reload to retry.');
          // Restore the destination, including the original Slack/Linear session fragment.
          location.replace(loginDestination());
        } catch (failure) { section.textContent = failure.message; }
      },
    });
    google.accounts.id.renderButton(document.getElementById('google-button'), {
      theme: 'outline', size: 'large', text: 'signin_with',
    });
  } catch (failure) { section.hidden=false; section.textContent = failure.message; }
})();
