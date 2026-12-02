import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import { App } from "./App";
import { ShareView } from "./views/ShareView";

/* A share link is its own credential, so a guest never meets the login
   gate. Branching here keeps App's hooks unconditional. */
const SHARE_MATCH = /^\/s\/([A-Za-z0-9_-]{8,})$/.exec(location.pathname);
import "./app.css";
import "@fontsource-variable/outfit";

/* Register the hand-written service worker (production builds only, so the
   vite dev server never fights a stale cache). */
if (import.meta.env.PROD && "serviceWorker" in navigator) {
  window.addEventListener("load", () => {
    navigator.serviceWorker
      .register("/sw.js")
      .catch((err) => console.error("[sw] register failed", err));
  });
}

createRoot(document.getElementById("root")!).render(
  <StrictMode>
    {SHARE_MATCH ? <ShareView shareId={SHARE_MATCH[1]} /> : <App />}
  </StrictMode>
);
