import type { Metadata } from "next";
import "./globals.css";

export const metadata: Metadata = {
  title: "RapidX AI — Realtime voice agents for business",
  description: "RapidX AI is the operating layer for multilingual voice agents that answer, qualify, and book customers in real time.",
};

export default function RootLayout({ children }: Readonly<{ children: React.ReactNode }>) {
  return (
    <html lang="en">
      <body suppressHydrationWarning>{children}</body>
    </html>
  );
}
