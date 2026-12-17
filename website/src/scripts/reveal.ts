// Adds `.active` once a block scrolls into view. The hidden starting state
// lives in custom.css behind `(scripting: enabled)`, so without JavaScript
// everything is simply visible.
const observer = new IntersectionObserver(
  (entries) => {
    for (const entry of entries) {
      if (!entry.isIntersecting) continue;
      entry.target.classList.add("active");
      observer.unobserve(entry.target);
    }
  },
  { rootMargin: "0px 0px -8% 0px" }
);
document.querySelectorAll(".reveal, .reveal-stagger").forEach((el) => observer.observe(el));
