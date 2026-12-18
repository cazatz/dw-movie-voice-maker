import React from "react";
import ReactDOM from "react-dom/client";
import { HashRouter, Routes, Route, Navigate, useLocation } from "react-router-dom";
import "./theme.css";
import { getToken } from "./api";
import Login from "./pages/Login";
import Workspaces from "./pages/Workspaces";
import Editor from "./pages/Editor";
import Settings from "./pages/Settings";
import Admin from "./pages/Admin";
import { ToastHost } from "./toast";

function Guard({ children }: { children: JSX.Element }) {
  const loc = useLocation();
  if (!getToken()) return <Navigate to="/login" replace state={{ from: loc.pathname }} />;
  return children;
}

ReactDOM.createRoot(document.getElementById("root")!).render(
  <React.StrictMode>
    <HashRouter>
      <Routes>
        <Route path="/login" element={<Login />} />
        <Route path="/workspaces" element={<Guard><Workspaces /></Guard>} />
        <Route path="/editor/:wsId" element={<Guard><Editor /></Guard>} />
        <Route path="/settings" element={<Guard><Settings /></Guard>} />
        <Route path="/admin" element={<Guard><Admin /></Guard>} />
        <Route path="*" element={<Navigate to="/workspaces" replace />} />
      </Routes>
      <ToastHost />
    </HashRouter>
  </React.StrictMode>
);
