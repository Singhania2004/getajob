// Everything works without this file; it only adds two conveniences.
document.addEventListener("click", (event) => {
  const link = event.target.closest("[data-apply]");
  const button = link && document.getElementById(`applied-${link.dataset.apply}`);
  if (button) {
    button.textContent = "Applied? Mark it";
    button.classList.add("nudge");
  }
});

const waiting = document.querySelector("[data-searching]");
if (waiting) {
  const timer = setInterval(async () => {
    const reply = await fetch("/search/status").catch(() => null);
    if (!reply || !reply.ok) return;
    const state = await reply.json();
    if (!state.running) {
      clearInterval(timer);
      waiting.textContent = `${state.message} `;
      const link = document.createElement("a");
      link.href = "/";
      link.textContent = "Show the updated list";
      waiting.append(link);
    }
  }, 4000);
}
