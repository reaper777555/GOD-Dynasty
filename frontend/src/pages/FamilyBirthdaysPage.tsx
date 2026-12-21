import { useEffect, useRef, useState } from "react";
import { useAuth } from "../auth";
import { EmptyState, ErrorState, LoadingState, Notice, PageTitle } from "../components/ui";
import { useResource } from "../hooks";
import "./family-birthdays.css";

interface BirthdayRow {
  user_id: string;
  name: string;
  day: number;
  month: number;
  next_on: string;
}

interface FamilyCalendar {
  today: string;
  rows: BirthdayRow[];
}

const months = [
  "Январь", "Февраль", "Март", "Апрель", "Май", "Июнь",
  "Июль", "Август", "Сентябрь", "Октябрь", "Ноябрь", "Декабрь",
];

const seasons = [
  { key: "winter", name: "Зима", months: [12, 1, 2] },
  { key: "spring", name: "Весна", months: [3, 4, 5] },
  { key: "summer", name: "Лето", months: [6, 7, 8] },
  { key: "autumn", name: "Осень", months: [9, 10, 11] },
];

const nameOrder = new Intl.Collator("ru");
const dateCountPlural = new Intl.PluralRules("ru");
const dateCountLabels = { one: "дата", few: "даты", many: "дат", other: "дат", zero: "дат", two: "даты" };
const normalizeSearch = (value: string) => value.normalize("NFC").trim().toLocaleLowerCase("ru-RU");
const matchesSearch = (row: BirthdayRow, query: string) => normalizeSearch(row.name).includes(query) || row.user_id.includes(query);

export function FamilyBirthdaysPage() {
  const { me } = useAuth();
  if (!me?.permissions.member) return <Notice tone="error">Календарь доступен участникам семьи GOD Dynasty.</Notice>;
  return <BirthdayCalendar viewerId={me.user.id} />;
}

function BirthdayCalendar({ viewerId }: { viewerId: string }) {
  const calendar = useResource<FamilyCalendar>("/api/me/birthdays", undefined, { pollIntervalMs: 30_000 });
  const [search, setSearch] = useState("");
  const [query, setQuery] = useState("");
  const [openMonth, setOpenMonth] = useState(0);
  const [suggestionsOpen, setSuggestionsOpen] = useState(false);
  const today = calendar.data?.today ?? "";
  const currentMonth = Number(today.slice(5, 7));
  const rows = calendar.data?.rows ?? [];
  const matches = query ? rows.filter(row => matchesSearch(row, query)) : rows;
  const matchingMonths = new Set(matches.map(row => row.month));
  const suggestionQuery = normalizeSearch(search);
  const suggestions = suggestionsOpen && suggestionQuery
    ? rows.filter(row => matchesSearch(row, suggestionQuery)).slice(0, 8) : [];
  const dates = new Map<number, BirthdayRow[]>();
  for (const row of rows) {
    const entries = dates.get(row.month);
    if (entries) entries.push(row);
    else dates.set(row.month, [row]);
  }
  for (const entries of dates.values()) {
    entries.sort((first, second) => Number(second.next_on === today) - Number(first.next_on === today)
      || first.day - second.day || nameOrder.compare(first.name, second.name));
  }

  return (
    <div className="family-birthdays">
      <PageTitle title="Дни рождения" />
      {calendar.loading && !calendar.data ? <LoadingState label="Загружаем календарь" /> : null}
      {calendar.error ? <ErrorState message={calendar.error} onRetry={() => void calendar.reload()} /> : null}
      {calendar.data && rows.length === 0 ? <EmptyState title="Дней рождения пока нет">
        Добавить дату можно в канале дней рождения в Discord.
      </EmptyState> : null}
      {rows.length > 0 ? (
        <form className="family-birthdays__filters" role="search" aria-label="Поиск по календарю"
          onSubmit={event => {
            event.preventDefault();
            const term = normalizeSearch(search);
            setQuery(term);
            setOpenMonth(term ? rows.find(row => matchesSearch(row, term))?.month ?? 0 : 0);
            setSuggestionsOpen(false);
          }}>
          <div className="family-birthdays__search-field" onBlur={event => {
            if (!event.currentTarget.contains(event.relatedTarget)) setSuggestionsOpen(false);
          }} onKeyDown={event => {
            if (event.key === "Escape") setSuggestionsOpen(false);
          }}>
            <label><span>Участник</span><input type="search" placeholder="Ник или ID участника"
              aria-label="Ник или ID участника" autoComplete="off" value={search}
              onFocus={() => setSuggestionsOpen(true)} onChange={event => {
                setSearch(event.target.value);
                setQuery("");
                setOpenMonth(0);
                setSuggestionsOpen(true);
              }} /></label>
            {suggestions.length ? (
              <ul className="family-birthdays__suggestions" aria-label="Найденные участники">
                {suggestions.map(row => (
                  <li key={row.user_id}><button type="button" onClick={() => {
                    setSearch(row.name);
                    setQuery(row.user_id);
                    setOpenMonth(row.month);
                    setSuggestionsOpen(false);
                  }}>{row.name}</button></li>
                ))}
              </ul>
            ) : null}
          </div>
          <button type="submit" className="family-birthdays__search-button">Найти</button>
          <p aria-live="polite">Найдено {matches.length} из {rows.length}</p>
        </form>
      ) : null}
      {calendar.data && query && matches.length === 0 ? (
        <EmptyState title="Участник не найден">Проверьте ник или ID участника.</EmptyState>
      ) : null}
      {calendar.data && seasons.map(season => {
        const displayedMonths = season.months.filter(number => !query || matchingMonths.has(number));
        if (!displayedMonths.length) return null;
        return (
          <section className="family-birthdays__season" data-season={season.key} key={season.key}
            id={`birthdays-${season.key}`} aria-labelledby={`birthday-season-title-${season.key}`}>
            <h2 id={`birthday-season-title-${season.key}`}>{season.name}</h2>
            <div className="family-birthdays__months">
              {displayedMonths.map(number => (
                <BirthdayMonth key={number} month={number} rows={dates.get(number) ?? []}
                  today={today} current={number === currentMonth} query={query} viewerId={viewerId}
                  open={openMonth === number} onOpen={() => setOpenMonth(number)} onClose={() => setOpenMonth(0)} />
              ))}
            </div>
          </section>
        );
      })}
    </div>
  );
}

function BirthdayMonth({ month, rows, today, current, query, viewerId, open, onOpen, onClose }: {
  month: number;
  rows: BirthdayRow[];
  today: string;
  current: boolean;
  query: string;
  viewerId: string;
  open: boolean;
  onOpen: () => void;
  onClose: () => void;
}) {
  const dialog = useRef<HTMLDialogElement>(null);
  const toggle = useRef<HTMLButtonElement>(null);
  const monthName = months[month - 1];
  const monthCode = String(month).padStart(2, "0");
  const titleId = `birthday-month-title-${month}`;
  const summaryId = `birthday-month-summary-${month}`;
  const dialogId = `birthday-dialog-${month}`;
  const dialogTitleId = `${dialogId}-title`;
  const summary = rows.length ? `${rows.length} ${dateCountLabels[dateCountPlural.select(rows.length)]}` : "Пока нет дат";
  const hasViewer = rows.some(row => row.user_id === viewerId);

  useEffect(() => {
    const element = dialog.current;
    if (!open || !element) return;
    if (typeof element.showModal === "function") element.showModal();
    else element.open = true;
    return () => {
      if (element.open && typeof element.close === "function") element.close();
    };
  }, [open]);

  useEffect(() => {
    if (open && query) dialog.current?.querySelector("[data-match]")?.scrollIntoView?.({ block: "nearest" });
  }, [open, query]);

  function close() {
    dialog.current?.close?.();
    onClose();
    toggle.current?.focus();
  }

  return (
    <div className="family-birthdays__month-slot">
      <article className="family-birthdays__month" aria-labelledby={titleId}
        data-current={current || undefined} data-viewer={hasViewer || undefined}>
        <header className="family-birthdays__month-header">
          <span className="month-number" aria-hidden="true">{monthCode}</span>
          <h3 className="family-birthdays__month-heading">
            <button ref={toggle} type="button" className="family-birthdays__month-toggle"
              aria-haspopup="dialog" aria-expanded={open} aria-controls={open ? dialogId : undefined}
              aria-labelledby={`${titleId} ${summaryId}`} onClick={onOpen}>
              <span id={titleId} className="family-birthdays__month-title">{monthName}
                {current ? <span className="sr-only">, текущий месяц</span> : null}
              </span>
              <span id={summaryId} className="family-birthdays__month-summary">{summary}
                <span className="family-birthdays__month-chevron" aria-hidden="true" />
              </span>
            </button>
          </h3>
        </header>
      </article>
      {open ? (
        <dialog ref={dialog} id={dialogId} className="family-birthdays__month family-birthdays__month-dialog"
          aria-labelledby={dialogTitleId} data-current={current || undefined}
          onCancel={event => { event.preventDefault(); close(); }} onClick={event => {
            if (event.target === event.currentTarget) close();
          }}>
          <header className="family-birthdays__month-header">
            <span className="month-number" aria-hidden="true">{monthCode}</span>
            <h3 id={dialogTitleId} className="family-birthdays__dialog-title">{monthName}</h3>
            <button type="button" className="family-birthdays__dialog-close" aria-label={`Закрыть ${monthName}`} onClick={close}>
              Закрыть
            </button>
          </header>
          {rows.length ? (
            <ul className="family-birthdays__dates" aria-label={`Дни рождения · ${monthName}`}>
              {rows.map(row => {
                const isToday = today === row.next_on;
                const isViewer = row.user_id === viewerId;
                const isMatch = !!query && matchesSearch(row, query);
                return (
                  <li key={row.user_id} data-today={isToday || undefined}
                    data-viewer={isViewer || undefined} data-match={isMatch || undefined}>
                    <time dateTime={row.next_on}>{String(row.day).padStart(2, "0")}.{monthCode}</time>
                    <a href={`https://discord.com/users/${row.user_id}`} target="_blank" rel="noreferrer">{row.name}</a>
                    {isViewer || isToday ? <div className="family-birthdays__date-labels">
                      {isViewer ? <span className="family-birthdays__viewer-badge">Вы</span> : null}
                      {isToday ? <span>Сегодня</span> : null}
                    </div> : null}
                  </li>
                );
              })}
            </ul>
          ) : <p className="family-birthdays__empty">Пока нет дат</p>}
        </dialog>
      ) : null}
    </div>
  );
}
