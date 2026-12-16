function setOpen(el: HTMLElement | null, open: boolean) {
  if (el) el.dataset.open = String(open);
}

const DROPDOWNS = [
  { toggle: "._cls-servicesToggle", dropdown: "._cls-servicesDropdown" },
  { toggle: "._cls-orgsToggle", dropdown: "._cls-orgsDropdown" },
  { toggle: "._cls-accountToggle", dropdown: "._cls-accountDropdown" },
];

export function initNavigation() {
  const menuButton = document.querySelector<HTMLElement>("._cls-navMenuButton");
  const menu = document.querySelector<HTMLElement>("._cls-navMenu");

  // Mobile menu
  let menuOpen = false;
  menuButton?.addEventListener("click", () => {
    menuOpen = !menuOpen;
    if (menuButton) menuButton.dataset.menuOpen = String(menuOpen);
    if (menu) menu.dataset.menuOpen = String(menuOpen);
  });

  // Opening a dropdown closes the others, and any outside click closes them all.
  const dropdowns = DROPDOWNS.map(({ toggle, dropdown }) => ({
    toggle: document.querySelector(toggle),
    dropdown: document.querySelector<HTMLElement>(dropdown),
  }));
  const closeAll = () => dropdowns.forEach(({ dropdown }) => setOpen(dropdown, false));

  dropdowns.forEach(({ toggle, dropdown }) => {
    toggle?.addEventListener("click", (e) => {
      e.stopPropagation();
      const open = dropdown?.dataset.open !== "true";
      closeAll();
      setOpen(dropdown, open);
    });
  });
  if (dropdowns.some(({ toggle }) => toggle)) document.addEventListener("click", closeAll);
}
