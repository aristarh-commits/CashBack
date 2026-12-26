/**
 * Страница клиента банка (/client/): свои предложения, начисления и выплаты.
 *
 * Отдельная точка входа: код админки сюда не попадает, а страница ходит
 * только в mobile_api и только с токеном своего клиента (session.ts).
 */
import { createRoot } from "react-dom/client";
import { ClientApp } from "./ClientApp";
import "./client.css";

createRoot(document.getElementById("client-root")!).render(<ClientApp />);
