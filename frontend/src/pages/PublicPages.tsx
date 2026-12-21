import { useFeatures } from "../features";
import { Welcome } from "./Welcome";
import { lazy, Suspense, useEffect, useState } from "react";
import { Link, useParams } from "react-router-dom";
import { useAuth } from "../auth";
import { ImagePreview } from "../components/ImagePreview";
import { useResource } from "../hooks";
import { formatDate, formatNumber } from "../lib";
import { discordLoginPath, publicAccountAction } from "../publicAccount";
import { siteBrandAssets, useSiteDesign, winterArtwork, winterEnds, winterStarts } from "../siteDesign";
import type { NewsArticle, NewsDetailResponse, NewsListResponse, RewardsResponse, ServerStatusResponse } from "../types";
import { ArrowLink, EmptyState, ErrorState, LoadingState } from "../components/ui";
import { NewYearCountdown } from "./NewYearCountdown";
import { godHomeNews } from "./homeNews";
import { ServerStatusList, ServerStatusStrip } from "./ServerStatusList";
import "./public-overview.css";

const minuteMs = 60_000;
const FamilyHome = lazy(() => import("./FamilyHome"));

function useSeasonClock() {
  const [now, setNow] = useState(Date.now);

  useEffect(() => {
    let timer: number;
    function update() {
      const current = Date.now();
      setNow(current);
      const untilNextMinute = minuteMs - current % minuteMs;
      timer = window.setTimeout(update, untilNextMinute);
    }
    update();
    return () => window.clearTimeout(timer);
  }, []);

  return now;
}

export function LandingPage() {
  const { me } = useAuth();
  const { design } = useSiteDesign();
  const { discord, market, servers } = useFeatures();
  const now = useSeasonClock();
  const winter = winterArtwork(design.seasonal, now);
  const account = publicAccountAction(me);
  const countdown = winter && now >= winterStarts && now < winterEnds;
  const status = useResource<ServerStatusResponse>(servers ? "/api/public/server-status" : null, undefined, { pollIntervalMs: 20_000 });
  const news = useResource<NewsListResponse>("/api/public/news");
  if (!servers && !me) return <Welcome articles={news.data?.items ?? []} />;
  return (
    <>
      <section className={["landing-intro", winter && "landing-intro--winter", countdown && "landing-intro--countdown"].filter(Boolean).join(" ")}
        id="top" aria-labelledby="landing-title">
        <div className="landing-intro__card">
          <div className="landing-intro__copy">
            <h1 id="landing-title">GOD <i>Dynasty</i></h1>
            <p>Семья на Majestic RP</p>
            <div className="landing-intro__actions">
              {account ? <Link className="button button--primary" to={account.path}>{account.label}</Link> : null}
              <Link className={`button ${account ? "button--secondary" : "button--primary"}`} to="/join">{me?.permissions.return_pending ? "Вернуться" : me?.permissions.member ? "Пригласить" : "Вступить в семью"}</Link>
              {market ? <a className="button button--secondary" href="/marketplace">Маркетплейс</a>
                : <a className="button button--secondary" href="/guides">Гайды</a>}
              {!me && discord ? <a className="button button--secondary" href={discordLoginPath}>Войти через Discord</a> : null}
            </div>
          </div>
          <figure className="landing-intro__emblem"><img
            src={winter ? siteBrandAssets.winter : siteBrandAssets.mark}
            alt={winter ? "Новогодняя эмблема GOD Dynasty" : "Чёрно-белая эмблема GOD Dynasty"} fetchPriority="high" />
          </figure>
          {countdown ? <NewYearCountdown /> : null}
        </div>
        {servers && <ServerStatusStrip resource={status} now={now} />}
      </section>

      {me?.permissions.member ? <Suspense fallback={null}><FamilyHome key={me.user.id} /></Suspense> : null}

      <section className="public-section latest-news">
        <div className="latest-news__heading"><h2>Новости</h2><ArrowLink to="/news">Все публикации</ArrowLink></div>
        {news.loading ? <div className="news-skeleton" aria-label="Загружаем новости"><i /><i /><i /></div> : null}
        {news.error ? <p className="compact-fallback" role="status">Новости временно недоступны.</p> : null}
        {news.data?.items.length === 0 ? <p className="compact-fallback">Опубликованных новостей пока нет.</p> : null}
        {news.data?.items.length ? <div className="news-preview-list">{godHomeNews(news.data.items).map((article) => <article key={article.slug}>
          {article.cover_url && /^[/]news[/]media[/][0-9]+[/]image(?:[?]|$)/.test(article.cover_url)
            ? <img src={article.cover_url} alt="" decoding="async" loading="lazy"
                onError={(event) => { event.currentTarget.hidden = true; }} /> : null}
          <p className="news-preview-list__title"><Link to={`/news/${encodeURIComponent(article.slug)}`}>{article.title}</Link></p><NewsMeta article={article} /></article>)}</div> : null}
      </section>

      {servers && <ServerStatusList resource={status} now={now} />}

      {discord && <section className="public-section activity-proof">
        <div className="activity-proof__intro reveal">
          <h2>Актив считается</h2>
          <p>Только реальное общение. Текст сообщений не читается и не хранится.</p>
        </div>
        <dl className="activity-figures reveal reveal--delay" aria-label="Правила начисления активности">
          <div><dt>＋</dt><dd>за сообщения</dd></div>
          <div><dt>＋</dt><dd>за время в голосе</dd></div>
          <div><dt>0</dt><dd>за AFK, соло и ожидание</dd></div>
        </dl>
        <div className="activity-proof__links">
          <ArrowLink to="/leaderboard">Открыть рейтинг</ArrowLink>
        </div>
      </section>}

      <footer className="public-footer">
        <div><strong>GOD DYNASTY</strong><span>Сообщество Majestic RP</span></div>
        <nav aria-label="Навигация в подвале"><Link to="/news">Новости</Link><Link to="/leaderboard">Рейтинг</Link><Link to="/join">{me?.permissions.return_pending ? "Вернуться" : me?.permissions.member ? "Пригласить" : "Вступить в семью"}</Link>{account
          ? <Link to={account.path}>{account.kind === "cabinet" ? "Кабинет" : account.label}</Link>
          : me || !discord ? null : <a href={discordLoginPath}>Войти</a>}</nav>
      </footer>
    </>
  );
}

function NewsMeta({ article }: { article: NewsArticle }) {
  const sourceName = article.source?.name || article.source_name || article.project;
  const sourceUrl = article.source?.url || article.source_url;
  return (
    <div className="news-meta">
      <time dateTime={article.published_at || article.updated_at}>{formatDate(article.published_at || article.updated_at)}</time>
      {sourceName ? sourceUrl ? <a href={sourceUrl} target="_blank" rel="noreferrer">{sourceName}</a> : <span>{sourceName}</span> : null}
    </div>
  );
}

function NewsCover({ article, variant }: { article: NewsArticle; variant: "index" | "detail" }) {
  const [failed, setFailed] = useState(false);
  if (!article.cover_url) return null;

  const unavailableLabel = `Обложка новости «${article.title}» недоступна`;
  const fallback = (
    <span className="news-cover__fallback" role="img" aria-label={unavailableLabel}>
      <img src={siteBrandAssets.mark} alt="" aria-hidden="true" />
      <span aria-hidden="true">Обложка недоступна</span>
    </span>
  );

  if (variant === "detail") {
    return <figure className="news-detail__cover">
      <ImagePreview key={article.cover_url} src={article.cover_url} alt={`Обложка новости «${article.title}»`} fallback={fallback} />
    </figure>;
  }

  return (
    <Link
      className="news-index__cover"
      to={`/news/${encodeURIComponent(article.slug)}`}
      aria-label={`Читать новость «${article.title}»`}
    >
      {failed ? fallback : <img src={article.cover_url} alt="" loading="lazy" decoding="async" onError={() => setFailed(true)} />}
    </Link>
  );
}

export function RewardsPage() {
  const { discord } = useFeatures();
  const resource = useResource<RewardsResponse>("/api/public/rewards");
  return (
    <div className="public-page">
      <header className="public-page__header public-page__header--split">
        <h1>Награды за активность</h1>
        <p>Баллы начисляются за участие в жизни семьи. Их можно обменять на доступные поощрения — без оплаты и продажи игровой валюты.</p>
      </header>
      {resource.loading ? <LoadingState label="Загружаем награды" /> : null}
      {resource.error ? <ErrorState message={resource.error} onRetry={() => void resource.reload()} /> : null}
      {resource.data?.items.length === 0 ? <EmptyState title="Список поощрений обновляется">Доступные награды скоро появятся здесь.</EmptyState> : null}
      {resource.data?.items.length ? (
        <>
          <div className="rewards-list">
            {resource.data.items.map((item) => (
              <article key={item.item_id}>
                <div><span className="reward-kind">Внутренняя награда</span><h2>{item.name}</h2><p>{item.description}</p></div>
                <div className="rewards-list__meta"><strong>Нужно {formatNumber(item.price)} баллов</strong><small>{item.stock === null ? "Доступно" : "Количество ограничено"}</small></div>
              </article>
            ))}
          </div>
          <p className="rewards-disclaimer">Не является продажей игровой валюты.</p>
        </>
      ) : null}
      <section className="public-login-strip">
        <p>Войдите через Discord, чтобы увидеть свои баллы активности и выбрать доступное поощрение.</p>
        {discord ? <a className="button button--primary" href="/oauth/start?return_to=%2Fshop">Войти через Discord</a>
          : <a className="button button--secondary" href="/join">Об участии</a>}
      </section>
    </div>
  );
}

export function NewsPage() {
  const resource = useResource<NewsListResponse>("/api/public/news");
  return (
    <div className="public-page news-page">
      <header className="public-page__header"><h1>Новости GOD</h1><p>Публикации проекта из связанного новостного потока и редакционные объявления состава.</p></header>
      {resource.loading ? <div className="news-skeleton" aria-label="Загружаем новости"><i /><i /><i /></div> : null}
      {resource.error ? <ErrorState message={resource.error} onRetry={() => void resource.reload()} /> : null}
      {resource.data?.items.length === 0 ? <EmptyState title="Новостей пока нет">После первой публикации она появится здесь.</EmptyState> : null}
      {resource.data?.items.length ? <div className="news-index">{resource.data.items.map((article) => <article className="news-card" key={article.slug}><NewsCover article={article} variant="index" /><div className="news-card__body"><h2><Link to={`/news/${encodeURIComponent(article.slug)}`}>{article.title}</Link></h2><p>{article.summary}</p><NewsMeta article={article} /><ArrowLink to={`/news/${encodeURIComponent(article.slug)}`}>Читать</ArrowLink></div></article>)}</div> : null}
    </div>
  );
}

export function NewsDetailPage() {
  const { slug = "" } = useParams();
  const resource = useResource<NewsDetailResponse>(
    slug ? `/api/public/news/${encodeURIComponent(slug)}` : null, undefined, { clearOnNotFound: true },
  );
  const article = resource.data?.article;
  return (
    <div className="public-page news-detail">
      {resource.loading ? <LoadingState label="Открываем публикацию" /> : null}
      {resource.error ? <ErrorState message={resource.error} onRetry={() => void resource.reload()} /> : null}
      {article ? <article><Link className="news-detail__back" to="/news">Все новости</Link><header><h1>{article.title}</h1><p>{article.summary}</p><NewsMeta article={article} /></header><NewsCover key={article.slug} article={article} variant="detail" /><div className="news-body">{(article.body || "").split(/\n{2,}/).filter(Boolean).map((paragraph, index) => <p key={`${article.slug}-${index}`}>{paragraph}</p>)}</div><footer>Обновлено {formatDate(article.updated_at, true)}</footer></article> : null}
    </div>
  );
}
