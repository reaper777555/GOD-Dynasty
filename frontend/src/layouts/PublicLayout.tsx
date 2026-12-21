import { NavLink, Outlet, useLocation } from "react-router-dom";
import { useFeatures } from "../features";
import { useAuth } from "../auth";
import { Brand } from "../components/ui";
import { discordLoginPath, publicAccountAction } from "../publicAccount";

export function PublicLayout() {
  const { status, me } = useAuth();
  const { discord } = useFeatures();
  const landing = useLocation().pathname === "/";
  const account = publicAccountAction(me);
  const joinIsMainAction = status === "authenticated" && !account;
  return (
    <div className={`public-shell${landing ? " public-shell--landing" : ""}`}>
      <a className="skip-link" href="#main-content">К содержанию</a>
      <header className="public-header">
        <Brand compact className="public-wordmark" />
        <nav className="public-nav" aria-label="Основная навигация">
          <div className="public-nav__links">
            <NavLink to="/news">Новости</NavLink>
            <NavLink to="/leaderboard">Рейтинг</NavLink>
            <a href="/marketplace">Маркет</a>
            <a href="/guides">Гайды</a>
            <a href="/animations">Анимации</a>
            <a href="/capture-map">Карта</a>
            {!joinIsMainAction ? <NavLink to="/join">{me?.permissions.member ? "Заявка" : "Вступить"}</NavLink> : null}
            <NavLink to="/tradehelper">TradeHelper</NavLink>
          </div>
          {status === "authenticated" ? (
            <NavLink className="public-nav__action" to={account?.path || "/join"}>
              {account?.kind === "cabinet" ? "Кабинет" : account?.label || "Вступить"}
            </NavLink>
          ) : discord ? (
            <a className="public-nav__action" href={discordLoginPath}>Войти</a>
          ) : null}
        </nav>
      </header>
      <main id="main-content">
        <Outlet />
      </main>
    </div>
  );
}
