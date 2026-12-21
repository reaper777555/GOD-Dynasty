// Only use artwork the operator explicitly included with this build.
const rankIcons = import.meta.glob<string>("../local-content/ranks/*.{png,webp}", {
  query: "?url", import: "default", eager: true,
});

export function godRankIcon(name: string): string | undefined {
  const key = name.trim().toLowerCase().replace(/\s+/gu, "-");
  if (!/^[\p{L}\p{N}_.-]+$/u.test(key)) return undefined;
  const path = "../local-content/ranks/" + key;
  return rankIcons[path + ".webp"] ?? rankIcons[path + ".png"];
}
