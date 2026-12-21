import { useState, type FormEvent } from "react";
import { Button, Notice, StatusMark, TableScroll } from "../components/ui";
import { formatNumber } from "../lib";
import {
  discordMessage, moscowInput, moscowToUtc, operationHref, prizeLabels, prizeSlots, timeLabel, useOperationWrite,
  type Channel, type DraftFields, type MarathonPost, type Operation, type OperationDetail, type PrizeSlot, type ResultRow,
  type Review, type Winner,
} from "./operations-api";

const defaultVoice = { voice_step_minutes: 15, voice_max_points: 60 };
const emptyPrizes = { first: 0, second: 0, third: 0, market: 0, site: 0 };
const durationDefault = 4 * 86_400_000;
const maxPrize = 1_000_000_000;

function initialDraft(preset?: Partial<DraftFields>, current?: Operation, copy?: Operation) {
  if (current) return {
    title: current.title, starts_at: moscowInput(current.starts_at), ends_at: moscowInput(current.ends_at),
    channel_ids: current.channel_ids, voice_step_minutes: current.voice_step_minutes,
    voice_max_points: current.voice_max_points, prizes: current.prizes,
    box_loading_points_per_day: current.box_loading_points_per_day ?? 0,
    marathon_evidence_enabled: current.marathon_evidence_enabled === true,
  };
  const start = Date.now();
  const duration = copy ? Math.max(Date.parse(copy.ends_at) - Date.parse(copy.starts_at), 60_000) : durationDefault;
  const source = copy || preset;
  return {
    title: source?.title ?? "",
    starts_at: moscowInput(copy ? new Date(start).toISOString() : source?.starts_at ?? new Date(start).toISOString()),
    ends_at: moscowInput(copy ? new Date(start + duration).toISOString() : source?.ends_at ?? new Date(start + duration).toISOString()),
    channel_ids: source?.channel_ids ?? [],
    voice_step_minutes: source?.voice_step_minutes ?? defaultVoice.voice_step_minutes,
    voice_max_points: source?.voice_max_points ?? defaultVoice.voice_max_points,
    box_loading_points_per_day: source?.box_loading_points_per_day ?? 0,
    marathon_evidence_enabled: copy?.marathon_evidence_enabled === true,
    prizes: source?.prizes ?? emptyPrizes,
  };
}

export function DraftEditor({ root, channels, preset, current, copy, reload, onDirty }: {
  root: string; channels: Channel[]; preset?: Partial<DraftFields>; current?: Operation; copy?: Operation;
  reload?: () => Promise<void>; onDirty?: (value: boolean) => void;
}) {
  const [values, setValues] = useState<DraftFields>(() => initialDraft(preset, current, copy));
  const [feedback, setFeedback] = useState("");
  const [validation, setValidation] = useState("");
  const { write, pending, error } = useOperationWrite();
  const channelOptions = [...channels, ...values.channel_ids.filter(id => !channels.some(channel => channel.id === id))
    .map(id => ({ id, name: `Канал ${id}` }))];

  function setField<K extends keyof DraftFields>(key: K, value: DraftFields[K]) {
    setValues(previous => ({ ...previous, [key]: value }));
    setFeedback("");
    setValidation("");
    onDirty?.(true);
  }

  function toggleChannel(id: string) {
    setField("channel_ids", values.channel_ids.includes(id) ? values.channel_ids.filter(item => item !== id) : [...values.channel_ids, id]);
  }

  function setPrize(slot: PrizeSlot, amount: number) {
    setField("prizes", { ...values.prizes, [slot]: amount });
  }

  async function save(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setValidation("");
    const title = values.title.trim();
    if (!title || !values.channel_ids.length || !values.starts_at || !values.ends_at || values.ends_at <= values.starts_at) {
      setValidation("Укажите название, хотя бы один войс и время окончания после начала.");
      return;
    }
    if (prizeSlots.reduce((sum, slot) => sum + values.prizes[slot], 0) > maxPrize) {
      setValidation("Общий фонд должен быть не больше 1 000 000 000 игровых $.");
      return;
    }
    const payload = { ...values, title, starts_at: moscowToUtc(values.starts_at), ends_at: moscowToUtc(values.ends_at),
      marathon_evidence_enabled: values.marathon_evidence_enabled === true };
    const result = await write<{ operation: Operation }>(current ? `${root}/${encodeURIComponent(current.id)}` : root,
      current ? "PUT" : "POST", payload);
    if (!result) return;
    if (!current) {
      window.location.assign(operationHref(true, result.operation.id));
      return;
    }
    setFeedback("Изменения сохранены.");
    onDirty?.(false);
    await reload?.();
  }

  return <form className="operation-form" onSubmit={event => void save(event)} aria-busy={pending}>
    <label>Название<input value={values.title} onChange={event => setField("title", event.target.value)} required maxLength={120} /></label>
    <div className="operation-fields">
      <label>Начало, МСК<input type="datetime-local" value={values.starts_at} onChange={event => setField("starts_at", event.target.value)} required /></label>
      <label>Окончание, МСК<input type="datetime-local" value={values.ends_at} onChange={event => setField("ends_at", event.target.value)} required /></label>
    </div>
    <Button type="button" className="operation-start-now" variant="quiet" disabled={pending}
      onClick={() => setField("starts_at", moscowInput(new Date().toISOString()))}>Поставить текущее время начала</Button>
    <fieldset>
      <legend>Войсы для зачёта</legend>
      {channelOptions.length ? <div className="operation-channel-options">
        {channelOptions.map(({ id, name }) => <label key={id} className="operation-checkbox">
          <input type="checkbox" checked={values.channel_ids.includes(id)} onChange={() => toggleChannel(id)} />{name}
        </label>)}
      </div> : <p className="text-muted">Список голосовых каналов пока недоступен. Обновите страницу для повторной проверки.</p>}
    </fieldset>
    <div className="operation-fields">
      <label>Минут за один балл<input type="number" min="1" max="240" step="1" value={values.voice_step_minutes}
        onChange={event => setField("voice_step_minutes", Number(event.target.value))} required /></label>
      <label>Максимум баллов за войс<input type="number" min="0" max="1000" step="1" value={values.voice_max_points}
        onChange={event => setField("voice_max_points", Number(event.target.value))} required /></label>
    </div>
    <label>Погрузка коробок за день
      <select value={values.box_loading_points_per_day ?? 0}
        onChange={event => setField("box_loading_points_per_day", Number(event.target.value))}>
        <option value="0">Выключено</option>
        <option value="5">5 баллов мероприятия</option>
        <option value="10">10 баллов мероприятия</option>
      </select>
    </label>
    <label className="operation-checkbox">
      <input type="checkbox" name="marathon_evidence_enabled" checked={values.marathon_evidence_enabled === true}
        onChange={event => setField("marathon_evidence_enabled", event.target.checked)} disabled={pending} />
      Автоматически принимать фото и видео из канала «Марафон»
    </label>
    <fieldset>
      <legend>Призы в игровых $</legend>
      <div className="operation-prize-fields">
        {prizeSlots.map(slot => <label key={slot}>{prizeLabels[slot]}<input type="number" min="0" max={maxPrize} step="1"
          value={values.prizes[slot]} onChange={event => setPrize(slot, Number(event.target.value))} required /></label>)}
      </div>
      <p className="text-muted">Общий фонд · {formatNumber(prizeSlots.reduce((sum, slot) => sum + values.prizes[slot], 0))} $</p>
    </fieldset>
    {validation || error ? <Notice tone="error">{validation || error}</Notice> : null}
    {feedback ? <Notice tone="success">{feedback}</Notice> : null}
    <div><Button type="submit" disabled={pending}>{pending ? "Сохраняем…" : current ? "Сохранить настройки" : "Сохранить черновик"}</Button></div>
  </form>;
}

const actionLabels = { publish: "Опубликовать", cancel: "Отменить", finalize: "Подвести итоги" } as const;
type Action = keyof typeof actionLabels;

export function AdminControls({ detail, url, reload, draftIsDirty }: {
  detail: OperationDetail; url: string; reload: () => Promise<void>; draftIsDirty: boolean;
}) {
  const { operation, rows } = detail;
  const [revising, setRevising] = useState<string | null>(null);
  const [notice, setNotice] = useState("");
  const { write, pending, error } = useOperationWrite();
  const state = operation.state;
  const canReview = state === "active" || state === "ended";
  const review = canReview ? rows.find(row => row.user_id === revising && row.ticket_id) : undefined;

  async function action(value: Action) {
    if (value === "cancel" && !window.confirm("Отменить выбранное мероприятие?")) return;
    if (value === "finalize" && !window.confirm("Зафиксировать итоговую таблицу и список к ручной выдаче?")) return;
    setNotice("");
    const result = await write<{ operation: Operation }>(`${url}/action`, "POST", { action: value });
    if (!result) return;
    setNotice(value === "publish" ? "Мероприятие опубликовано." : value === "cancel" ? "Мероприятие отменено." : "Результаты зафиксированы.");
    await reload();
  }

  return <>
    <section className="operation-panel" aria-label="Управление мероприятием">
      <div className="operation-actions">
        {state === "draft" ? <Button type="button" disabled={pending || draftIsDirty} onClick={() => void action("publish")}>
          {Date.parse(operation.starts_at) > Date.now() ? "Запланировать" : "Запустить сейчас"}
        </Button> : null}
        {state === "ended" ? <Button type="button" disabled={pending} onClick={() => void action("finalize")}>Подвести итоги</Button> : null}
        {state === "scheduled" || state === "active" ? <Button type="button" variant="secondary" disabled={pending}
          onClick={() => void action("cancel")}>Отменить мероприятие</Button> : null}
        <a className="button button--secondary" href={operationHref(true, operation.id, "copy")}>Повторить мероприятие</a>
      </div>
      {state === "draft" && draftIsDirty ? <p className="text-muted">Сохраните изменения перед публикацией.</p> : null}
      {error ? <Notice tone="error">{error}</Notice> : null}
      {notice ? <Notice tone="success">{notice}</Notice> : null}
    </section>
    {canReview ? <section className="operation-panel">
      <h2>Проверка заданий</h2>
      {operation.marathon_evidence_enabled === true ? <p>Фото и видео из канала «Марафон» за время мероприятия появляются здесь автоматически. Задания засчитываются после проверки.</p> : null}
      {rows.some(row => row.ticket_id) ? <ul className="operation-review-list">
        {rows.filter(row => row.ticket_id).map(row => <li key={row.user_id}>
          <div><strong>{row.display_name || `Discord ${row.user_id}`}</strong>
            {row.submitted_at ? <small>{timeLabel(row.submitted_at)}</small> : null}
            <StatusMark label={row.marathon_evidence_pending ? "Новые материалы" : row.reviewed ? "Проверено" : "На проверке"}
              tone={row.reviewed && !row.marathon_evidence_pending ? "success" : "warning"} /></div>
          <Button type="button" variant="secondary" aria-expanded={revising === row.user_id}
            onClick={() => setRevising(revising === row.user_id ? null : row.user_id)}>Проверить</Button>
        </li>)}
      </ul> : <p className="text-muted">Обращения участников появятся здесь после отправки заданий.</p>}
      {review ? <ReviewForm key={`${review.user_id}:${review.marathon_evidence_version ?? ""}`} url={url} row={review} reload={reload} /> : null}
    </section> : null}
  </>;
}

export function MarathonEvidenceLinks({ posts = [] }: { posts?: MarathonPost[] }) {
  const links = posts.filter(post => discordMessage.test(post.url) && Number.isFinite(Date.parse(post.posted_at)))
    .sort((first, second) => Date.parse(second.posted_at) - Date.parse(first.posted_at)).slice(0, 20);
  if (!links.length) return null;
  return <section aria-label="Материалы из Марафона">
    <h3>Материалы из «Марафона»</h3>
    <ul className="operation-rules">
      {links.map(({ url, posted_at }) => <li key={url}>
        <a className="text-link" href={url} target="_blank" rel="noopener noreferrer">Сообщение от {timeLabel(posted_at)}</a>
      </li>)}
    </ul>
  </section>;
}

function ReviewForm({ row, url, reload }: { row: ResultRow; url: string; reload: () => Promise<void> }) {
  const [feedback, setFeedback] = useState("");
  const { write, pending, error } = useOperationWrite();

  async function save(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const data = new FormData(event.currentTarget);
    const market = data.get("market") === "on";
    const site = data.get("site") === "on";
    const review: Review = {
      challenge_evenings: Number(data.get("challenge_evenings")), duo: data.get("duo") === "on", frame: data.get("frame") === "on",
      market, site, market_merit: market ? Number(data.get("market_merit")) : 0, site_merit: site ? Number(data.get("site_merit")) : 0,
      marathon_evidence_version: row.marathon_evidence_version,
    };
    setFeedback("");
    const result = await write<{ ok: boolean }>(`${url}/reviews/${encodeURIComponent(row.user_id)}`, "POST", review);
    if (result) { setFeedback("Проверка сохранена."); await reload(); }
  }

  return <form className="operation-form operation-review-form" onSubmit={event => void save(event)} aria-busy={pending}>
    <h3>{row.display_name || `Discord ${row.user_id}`}</h3>
    <a className="text-link" href={`/staff/support/${encodeURIComponent(row.ticket_id ?? "")}`} target="_blank" rel="noopener noreferrer">Открыть обращение участника</a>
    <MarathonEvidenceLinks posts={row.marathon_posts} />
    <div className="operation-fields">
      <label>Командные вечера<select name="challenge_evenings" defaultValue={row.challenge_evenings || 0}>
        <option value="0">0</option><option value="1">1</option><option value="2">2</option>
      </select></label>
      <div className="operation-checkboxes">
        <label className="operation-checkbox"><input type="checkbox" name="duo" defaultChecked={row.duo} />Дуэт подтверждён</label>
        <label className="operation-checkbox"><input type="checkbox" name="frame" defaultChecked={row.frame} />Кадр подтверждён</label>
      </div>
    </div>
    <div className="operation-fields">
      <label className="operation-checkbox"><input type="checkbox" name="market" defaultChecked={row.market} />Маркет подтверждён</label>
      <label>Оценка для номинации «Маркет»<input name="market_merit" type="number" min="0" max="100" step="1" defaultValue={row.market_merit || 0} required /></label>
      <label className="operation-checkbox"><input type="checkbox" name="site" defaultChecked={row.site} />Сайт или бот подтверждены</label>
      <label>Оценка для номинации «Улучшение GOD»<input name="site_merit" type="number" min="0" max="100" step="1" defaultValue={row.site_merit || 0} required /></label>
    </div>
    {error ? <Notice tone="error">{error}</Notice> : null}
    {feedback ? <Notice tone="success">{feedback}</Notice> : null}
    <div><Button type="submit" disabled={pending}>Сохранить проверку</Button></div>
  </form>;
}

export function PrizeResults({ winners, canPay, url, reload }: {
  winners: Winner[]; canPay: boolean; url: string; reload: () => Promise<void>;
}) {
  const { write, pending, error } = useOperationWrite();

  async function paid(winner: Winner) {
    if (!window.confirm(`Отметить ручную выплату ${formatNumber(winner.amount)} $?`)) return;
    const result = await write<{ ok: boolean }>(`${url}/winners/${encodeURIComponent(winner.slot)}/paid`, "POST", {});
    if (result) await reload();
  }

  return <section className="operation-panel">
    <h2>Призовые места</h2>
    {canPay ? <p className="text-muted">Выдайте приз вручную в игре и отметьте выплату.</p> : null}
    <TableScroll label="Призовые места">
      <table className="operation-table operation-payouts">
        <thead><tr><th scope="col">Приз</th><th scope="col">Участник</th><th scope="col">Сумма</th><th scope="col">Выдача</th></tr></thead>
        <tbody>{winners.map(winner => <tr key={winner.slot}>
          <th scope="row">{prizeLabels[winner.slot]}</th>
          <td>{winner.display_name || (canPay ? `Discord ${winner.user_id}` : "Участник GOD")}</td>
          <td>{formatNumber(winner.amount)} $</td>
          <td>{winner.paid_at ? <StatusMark label="Выдано" tone="success" /> : canPay
            ? <Button type="button" variant="secondary" disabled={pending} onClick={() => void paid(winner)}>Отметить выплату</Button>
            : <StatusMark label="Ожидает выдачи" tone="warning" />}</td>
        </tr>)}</tbody>
      </table>
    </TableScroll>
    {error ? <Notice tone="error">{error}</Notice> : null}
  </section>;
}
