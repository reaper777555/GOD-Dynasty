// Limit the home preview only. Keep all posts in the full news feed.
export function godHomeNews<T extends { title: string; published_at: string | null; project?: string }>(items: T[]) {
  const seen = new Set<string>();
  const preview: T[] = [];
  for (const item of items) {
    const title = item.title.toLowerCase().replace(/\s+/g, " ").trim();
    const published = Date.parse(item.published_at ?? "");
    if (Number.isFinite(published)) {
      const day = new Date(published + 3 * 3600000).toISOString().slice(0, 10);
      const anniversary = /день рождения/.test(title) &&
        (title.match(/сервера? ([a-z]{3,})\b/)?.[1] ?? title.match(/\b([a-z]{3,}) отмечает/)?.[1]);
      const key = [day, item.project, anniversary ? "birthday/" + anniversary : title].join("|");
      if (seen.has(key)) continue;
      seen.add(key);
    }
    preview.push(item);
    if (preview.length === 3) break;
  }
  return preview;
}
