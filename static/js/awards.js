(() => {
  const timers = new WeakMap();
  let lastMessage = "";

  function report(button, ok, customMessage) {
    const tip = button.nextElementSibling;
    if (!tip) return;
    clearTimeout(timers.get(button));
    button.removeAttribute("data-copied");
    button.removeAttribute("data-failed");
    let message = customMessage || (ok ? "Link copied" : "Copy failed");
    if (message === lastMessage) message += "\u00A0";
    lastMessage = message;
    tip.textContent = "";
    void button.offsetWidth;
    button.setAttribute(ok ? "data-copied" : "data-failed", "");
    requestAnimationFrame(() => {
      tip.textContent = message;
    });
    timers.set(
      button,
      setTimeout(() => {
        button.removeAttribute("data-copied");
        button.removeAttribute("data-failed");
        tip.textContent = "";
      }, 2200)
    );
  }

  async function shareOrCopy(button, target) {
    const url =
      button.dataset.shareUrl ||
      (target ? (target.innerText || target.textContent || "").trim() : window.location.href);
    const title = button.dataset.shareTitle || document.title;
    if (!url) return;

    if (typeof navigator.share === "function" && matchMedia("(pointer: coarse)").matches) {
      try {
        await navigator.share({ title, url });
        report(button, true, "Shared");
        return;
      } catch (err) {
        if (err && err.name === "AbortError") return;
      }
    }

    try {
      await navigator.clipboard.writeText(url);
      report(button, true, "Link copied");
    } catch {
      report(button, false, "Copy failed");
    }
  }

  if ("CommandEvent" in window) {
    document.addEventListener(
      "command",
      (event) => {
        if (event.command === "--copy") {
          shareOrCopy(event.source, event.target);
        }
      },
      true
    );
  } else {
    document.addEventListener("click", (event) => {
      if (event.defaultPrevented) return;
      const button = event.target.closest('button[command="--copy"]');
      if (!button) return;
      const target = document.getElementById(button.getAttribute("commandfor"));
      shareOrCopy(button, target);
    });
  }
})();
