// Small helpers for the pages. Everything can be read without them, but the forms need the
// bot check at the end.

// ── Choosing the visitor's time zone ────────────────────────────────────────

const timezone = document.querySelector("#timezone");
if (timezone && !timezone.value) {
  const here = Intl.DateTimeFormat().resolvedOptions().timeZone;
  // Some browsers still use an old name, such as Asia/Calcutta.
  const names = (option) => [option.value, ...(option.dataset.old ?? "").split(" ")];
  const match = [...timezone.options].find((option) => names(option).includes(here));
  if (match) match.selected = true;
}

// ── When the first issue would arrive ───────────────────────────────────────

const firstIssue = document.querySelector("[data-first-issue]");
if (firstIssue) {
  const now = new Date();
  const next = new Date(now);
  next.setHours(8, 0, 0, 0);
  if (next <= now) next.setDate(next.getDate() + 1);
  const hours = Math.round((next - now) / 3_600_000);
  firstIssue.textContent = hours > 1 ? `in ${hours} hours` : "in about an hour";
}

// ── Adding a topic to the description, one per line ─────────────────────────

for (const ideas of document.querySelectorAll("[data-adds-to]")) {
  const text = document.getElementById(ideas.dataset.addsTo);
  const lines = () => text.value.split("\n").filter((line) => line.trim());
  const same = (one, other) => one.trim().toLowerCase() === other.toLowerCase();
  const refresh = () => {
    for (const button of ideas.querySelectorAll("button")) {
      const isThere = lines().some((line) => same(line, button.textContent));
      button.setAttribute("aria-pressed", isThere);
    }
  };
  ideas.addEventListener("click", ({ target }) => {
    if (target.localName !== "button") return;
    const others = lines().filter((line) => !same(line, target.textContent));
    const isThere = target.getAttribute("aria-pressed") === "true";
    text.value = (isThere ? others : [...others, target.textContent]).join("\n");
    refresh();
  });
  text.addEventListener("input", refresh);
  refresh();
  ideas.hidden = false;
}

// ── Showing that a pressed button is at work ────────────────────────────────

function setBusy(button, isBusy) {
  if (!button?.dataset.busy) return;
  button.dataset.label ??= button.textContent;
  button.textContent = isBusy ? button.dataset.busy : button.dataset.label;
  button.setAttribute("aria-disabled", isBusy);
}

function isBusy(form) {
  return [...form.elements].some((item) => item.getAttribute("aria-disabled") === "true");
}

for (const form of document.querySelectorAll("form:not([data-checked])")) {
  form.addEventListener("submit", (event) => {
    if (isBusy(form)) return event.preventDefault();
    setBusy(event.submitter, true);
  });
}

// ── The bot check ───────────────────────────────────────────────────────────

const CHECK = "https://challenges.cloudflare.com/turnstile/v0/api.js?render=explicit";

for (const form of document.querySelectorAll("form[data-checked]")) {
  const box = form.querySelector(".bot-check");
  const problem = form.querySelector("[data-bot-problem]");
  let widget;
  let hasStarted = false;
  let isPassed = false;
  let isSent = false;
  let pressed; // the button that has to wait until the check is done

  const fail = () => {
    problem.hidden = false;
    setBusy(pressed, false);
    pressed = undefined;
    return true;
  };

  const show = () => {
    widget = turnstile.render(box, {
      sitekey: box.dataset.siteKey,
      appearance: "interaction-only",
      size: box.clientWidth < 300 ? "compact" : "flexible",
      theme: "light",
      "before-interactive-callback": () => box.classList.add("is-asking"),
      "after-interactive-callback": () => box.classList.remove("is-asking"),
      callback() {
        isPassed = true;
        problem.hidden = true;
        if (pressed) form.requestSubmit(pressed);
      },
      "expired-callback": () => (isPassed = false),
      "error-callback": fail,
    });
  };

  // Nothing is loaded from Cloudflare until someone uses the form.
  const begin = () => {
    if (hasStarted) return;
    hasStarted = true;
    const script = document.createElement("script");
    script.src = CHECK;
    script.onload = show;
    script.onerror = () => {
      hasStarted = false;
      fail();
    };
    document.head.append(script);
  };
  form.addEventListener("focusin", begin);
  form.addEventListener("pointerdown", begin);

  form.addEventListener("submit", (event) => {
    if (isPassed && !isSent) {
      isSent = true;
      setBusy(event.submitter, true);
      return;
    }
    event.preventDefault();
    if (pressed || isSent) return;
    pressed = event.submitter;
    setBusy(pressed, true);
    begin();
  });

  // Each check works once, so someone who comes back to this page needs another one.
  addEventListener("pageshow", ({ persisted }) => {
    if (!persisted) return;
    form.querySelectorAll("[data-busy]").forEach((button) => setBusy(button, false));
    pressed = undefined;
    isPassed = isSent = false;
    if (widget) turnstile.reset(widget);
  });
}
