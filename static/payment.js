const statusUrl = new URL(window.location.href);
statusUrl.searchParams.set('status', '1');

async function checkPayment() {
  try {
    const response = await fetch(statusUrl, { cache: 'no-store' });
    if (response.status === 404) {
      window.location.reload();
      return;
    }
    if (response.ok) {
      const state = await response.json();
      if (state.paid || state.used) {
        window.location.reload();
        return;
      }
    }
  } catch {
    // Keep the payment reference visible while the mobile connection recovers.
  }
  window.setTimeout(checkPayment, 4000);
}

window.setTimeout(checkPayment, 4000);
