"use client";

import Link from "next/link";
import { useRouter } from "next/navigation";
import { useState, type FormEvent } from "react";
import { ApiError, describeError, login } from "@/lib/api";
import { Button, Field, Notice } from "@/components/ui";

export default function LoginPage() {
  const router = useRouter();
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [pending, setPending] = useState(false);
  const [error, setError] = useState<string | null>(null);

  async function submit(e: FormEvent) {
    e.preventDefault();
    setPending(true);
    setError(null);
    try {
      await login(email, password);
      router.replace("/");
    } catch (err) {
      setError(err instanceof ApiError && err.status === 401 ? "Invalid email or password." : describeError(err));
    } finally {
      setPending(false);
    }
  }

  return (
    <main className="login-wrap" id="main">
      <div className="login-card stack">
        <div>
          <h1>Sign in to Relay</h1>
          <p style={{ color: "var(--text-muted)" }}>Workspace console for gateway keys, routing and usage.</p>
        </div>
        <form className="panel" onSubmit={submit} aria-label="Sign in">
          <div className="panel-body stack-sm">
            {error ? <Notice tone="danger">{error}</Notice> : null}
            <Field label="Email" htmlFor="email">
              <input id="email" type="email" autoComplete="username" required value={email} onChange={(e) => setEmail(e.target.value)} />
            </Field>
            <Field label="Password" htmlFor="password">
              <input id="password" type="password" autoComplete="current-password" required value={password} onChange={(e) => setPassword(e.target.value)} />
            </Field>
            <Button type="submit" variant="primary" disabled={pending}>
              {pending ? "Signing in" : "Sign in"}
            </Button>
          </div>
        </form>
        <p style={{ color: "var(--text-muted)", fontSize: "0.875rem" }}>
          Accounts are created by a workspace operator. This is a portfolio project: read the <Link href="/terms">terms</Link> and{" "}
          <Link href="/privacy">privacy notice</Link>.
        </p>
      </div>
    </main>
  );
}
