import type { Metadata } from "next";
import Link from "next/link";
import "./globals.css";

export const metadata: Metadata = {
  title: "oncall-agent",
  description: "Incidents opened from alerts, investigated by an AI on-call engineer",
};

export default function RootLayout({ children }: { children: React.ReactNode }) {
  return (
    <html lang="en">
      <body>
        <header className="topbar">
          <Link href="/" className="brand">
            <span className="brand-mark" aria-hidden />
            oncall-agent
          </Link>
          <span className="muted">incidents</span>
        </header>
        <main className="container">{children}</main>
      </body>
    </html>
  );
}
