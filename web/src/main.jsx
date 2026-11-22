import React from "react";
import ReactDOM from "react-dom/client";
import { HeroUIProvider, ToastProvider } from "@heroui/react";
import App from "./App.jsx";
import "./index.css";

ReactDOM.createRoot(document.getElementById("root")).render(
  <React.StrictMode>
    <HeroUIProvider>
      {/* 全局通知：替换原生 window.alert */}
      <ToastProvider placement="top-right" toastProps={{ timeout: 4000 }} />
      <main className="mx-auto w-full max-w-[1560px] px-4 py-4 sm:px-6 sm:py-5 lg:px-8">
        <App />
      </main>
    </HeroUIProvider>
  </React.StrictMode>
);
