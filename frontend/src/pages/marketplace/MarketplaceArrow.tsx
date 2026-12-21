export function MarketplaceArrow({ direction }: { direction: "previous" | "next" }) {
  return <svg width="14" height="14" viewBox="0 0 16 16" fill="none" aria-hidden="true">
    <path d={direction === "previous" ? "m10 3-5 5 5 5" : "m6 3 5 5-5 5"}
      stroke="currentColor" strokeWidth="1.65" strokeLinecap="round" strokeLinejoin="round" />
  </svg>;
}
