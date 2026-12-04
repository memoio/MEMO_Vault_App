import React from "react";
import ReactDOM from "react-dom/client";
import App from "./App";
import { I18nProvider } from "./i18n";
import OwnerSessionGate from "./OwnerSessionGate";
import "./styles.css";

ReactDOM.createRoot(document.getElementById("root")!).render(
  <React.StrictMode>
    <I18nProvider>
      <OwnerSessionGate><App /></OwnerSessionGate>
    </I18nProvider>
  </React.StrictMode>,
);
