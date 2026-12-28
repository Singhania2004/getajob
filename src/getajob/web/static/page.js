// Everything works without this file; it only adds conveniences.
document.addEventListener("click", (event) => {
  const link = event.target.closest("[data-apply]");
  const button = link && document.getElementById(`applied-${link.dataset.apply}`);
  if (button) {
    button.textContent = "Applied? Mark it";
    button.classList.add("nudge");
  }
});

// True if moving on would lose something typed, or the user's place in a long list.
function occupied() {
  const fields = [...document.querySelectorAll("input:not([type=hidden]), textarea")];
  const changed = (f) =>
    f.type === "checkbox" ? f.checked !== f.defaultChecked : f.value !== f.defaultValue;
  return window.scrollY > 300 || fields.some(changed);
}

// Ask how a task is going until it ends, then show the result, or a link to it.
function follow(url, text, every, ended) {
  let missed = 0;
  const timer = setInterval(async () => {
    const reply = await fetch(url, { cache: "no-store" }).catch(() => null);
    if (!reply || !reply.ok) {
      missed += 1;
      if (missed === 3) text.textContent = "No answer from getajob. Is it still running?";
      return;
    }
    missed = 0;
    const state = await reply.json();
    text.textContent = state.message;
    if (state.running) return;
    clearInterval(timer);
    ended(state);
  }, every);
}

function linkTo(href, label) {
  const link = document.createElement("a");
  link.href = href;
  link.textContent = label;
  return link;
}

const searching = document.querySelector("[data-searching]");
if (searching) {
  follow("/search/status", searching, 4000, () => {
    if (location.pathname === "/" && !occupied()) location.assign("/");
    else searching.append(" ", linkTo("/", "Show the updated list"));
  });
}

const working = document.querySelector("[data-ai]");
if (working) {
  follow("/ai/status", working.querySelector("span"), 2000, (state) => {
    working.querySelector("form").remove();
    working.removeAttribute("data-ai");
    working.classList.toggle("failed", state.failed);
    if (state.failed) return;
    const here = location.pathname;
    const expected = state.link === here || (here !== "/" && state.link.startsWith(`${here}/`));
    if (expected && !occupied()) location.assign(state.link);
    else working.append(" ", linkTo(state.link, "Show it"));
  });
}
