// Sheet tabs: the selected tab is one thumb that slides between tabs and melts
// into the sheet below it. The leading edge moves first and the trailing edge
// follows, so the thumb stretches on the way over. Shared by the hero terminal
// and every install snippet.

export interface SheetTabs {
  select(index: number): void;
}

export function initSheetTabs(
  root: HTMLElement,
  onSelect?: (index: number, byUser: boolean) => void
): SheetTabs | null {
  const strip = root.querySelector<HTMLElement>(".sheet-strip");
  const thumb = root.querySelector<HTMLElement>(".sheet-thumb");
  const tabs = [...root.querySelectorAll<HTMLElement>(".sheet-tab")];
  const panels = [...root.querySelectorAll<HTMLElement>(".sheet-panel")];
  if (!strip || !thumb || tabs.length === 0) return null;

  let current = Math.max(
    0,
    tabs.findIndex((t) => t.getAttribute("aria-selected") === "true")
  );

  function place(): void {
    const tab = tabs[current];
    const row = thumb!.parentElement!;
    thumb!.style.left = `${tab.offsetLeft}px`;
    thumb!.style.right = `${row.clientWidth - tab.offsetLeft - tab.offsetWidth}px`;
  }

  function select(index: number, byUser: boolean): void {
    if (index !== current) {
      strip!.dataset.dir = index > current ? "right" : "left";
      current = index;
      tabs.forEach((t, i) => {
        t.setAttribute("aria-selected", String(i === index));
        t.tabIndex = i === index ? 0 : -1;
      });
      panels.forEach((p, i) => p.classList.toggle("is-on", i === index));
      place();
      // Scroll the strip only. scrollIntoView would also move the page, which
      // is wrong when the terminal advances by itself.
      const tab = tabs[index];
      const behavior = matchMedia("(prefers-reduced-motion: reduce)").matches ? "auto" : "smooth";
      strip!.scrollTo({
        left: tab.offsetLeft - (strip!.clientWidth - tab.offsetWidth) / 2,
        behavior,
      });
    }
    onSelect?.(index, byUser);
  }

  tabs.forEach((tab, i) => {
    tab.addEventListener("click", () => select(i, true));
    tab.addEventListener("keydown", (e) => {
      const last = tabs.length - 1;
      const next =
        e.key === "ArrowRight" ? (i === last ? 0 : i + 1)
        : e.key === "ArrowLeft" ? (i === 0 ? last : i - 1)
        : e.key === "Home" ? 0
        : e.key === "End" ? last
        : -1;
      if (next < 0) return;
      e.preventDefault();
      select(next, true);
      tabs[next].focus({ preventScroll: true });
    });
  });

  place();
  // Tab widths change when the web font arrives and when the viewport does.
  const observer = new ResizeObserver(place);
  tabs.forEach((t) => observer.observe(t));
  observer.observe(strip);
  strip.classList.add("is-ready");

  return { select: (index) => select(index, false) };
}
