// Läuft blockierend im <head>, damit beim Laden nicht kurz das falsche Theme erscheint.
(() => {
  let theme = null;
  try { theme = localStorage.getItem("klangdock-theme"); } catch { /* Speicher gesperrt */ }
  if (["dark", "grey", "light"].includes(theme)) document.documentElement.dataset.theme = theme;
})();
