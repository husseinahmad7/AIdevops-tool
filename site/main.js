"use strict";

const stages = [
  {
    gate: "Review before execution",
    blue: "Serving",
    green: "Planned",
    blueDescription: "Keeps serving traffic",
    greenDescription: "Sealed; not started",
    description: "Review and authorize the exact host plan before applying it. The candidate is a sealed release; its containers have not started.",
  },
  {
    gate: "Authorized plan admitted",
    blue: "Serving",
    green: "Staged",
    blueDescription: "Still handling requests",
    greenDescription: "Contracts checked",
    description: "After host authorization, applying the plan starts the candidate beside the current release. Readiness and declared HTTP contracts are checked before traffic moves.",
  },
  {
    gate: "Observe the routed release",
    blue: "Draining",
    green: "Serving",
    blueDescription: "Retires after verification",
    greenDescription: "Routes and contracts checked",
    description: "The route changes to the new generation. Routed checks and a soak period precede retirement; the journal records the action and recovery outcomes separately.",
  },
];

const tabs = [...document.querySelectorAll("[role=tab]")];
const panel = document.getElementById("stage-description");
function selectStage(index, focus = false) {
  const stage = stages[index];
  tabs.forEach((tab, position) => {
    tab.setAttribute("aria-selected", String(position === index));
    tab.tabIndex = position === index ? 0 : -1;
  });
  document.getElementById("generation-map").dataset.stage = String(index);
  document.getElementById("gate-label").textContent = stage.gate;
  document.getElementById("blue-badge").textContent = stage.blue;
  document.getElementById("green-badge").textContent = stage.green;
  document.getElementById("blue-description").textContent = stage.blueDescription;
  document.getElementById("green-description").textContent = stage.greenDescription;
  panel.textContent = stage.description;
  panel.setAttribute("aria-labelledby", tabs[index].id);
  if (focus) tabs[index].focus();
}

tabs.forEach((tab, index) => {
  tab.addEventListener("click", () => selectStage(index));
  tab.addEventListener("keydown", (event) => {
    let next;
    if (event.key === "ArrowRight") next = (index + 1) % tabs.length;
    if (event.key === "ArrowLeft") next = (index + tabs.length - 1) % tabs.length;
    if (event.key === "Home") next = 0;
    if (event.key === "End") next = tabs.length - 1;
    if (next !== undefined) {
      event.preventDefault();
      selectStage(next, true);
    }
  });
});

const copyButton = document.getElementById("copy-command");
if (navigator.clipboard && window.isSecureContext) {
  copyButton.hidden = false;
  copyButton.addEventListener("click", async () => {
    const status = document.getElementById("copy-status");
    try {
      await navigator.clipboard.writeText(document.getElementById("setup-commands").textContent);
      status.textContent = "Setup commands copied.";
    } catch {
      status.textContent = "Clipboard unavailable. Select the commands above to copy them.";
    }
  });
}
