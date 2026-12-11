(() => {
    const { revision } = document.currentScript.dataset;
    let checking = false;
    let navigating = false;

    async function checkForUpdate() {
        if (checking || navigating || document.hidden) return;
        checking = true;
        try {
            const response = await fetch(window.location.href, { method: "HEAD", cache: "no-store" });
            const changed = response.ok && response.headers.get("X-Lifelong-Revision") !== revision;
            if (!changed && !response.redirected && response.status !== 404) return;

            navigating = true;
            if (response.redirected) {
                window.location.replace(response.url);
            } else {
                window.location.reload();
            }
        } catch {
            // A disconnected tab can catch up on the next check.
        } finally {
            checking = false;
        }
    }

    window.setInterval(checkForUpdate, 2000);
    document.addEventListener("visibilitychange", () => {
        if (!document.hidden) void checkForUpdate();
    });
})();
