"use client";

import Link from "next/link";
import { useRouter } from "next/navigation";
import { useCallback, useState, type FormEvent } from "react";
import { ApiError, describeError, login, loginWithGoogle } from "@/lib/api";
import { Button, Field, Notice } from "@/components/ui";
import { GoogleSignInButton } from "@/components/google-sign-in";

export default function LoginPage() {
  const router = useRouter();
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [pending, setPending] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const handleGoogleCredential = useCallback(async (credential: string) => {
    setPending(true);
    setError(null);
    try {
      await loginWithGoogle(credential);
      router.replace("/");
    } catch (err) {
      setError(describeError(err));
    } finally {
      setPending(false);
    }
  }, [router]);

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
          <p className="text-muted">Workspace console for gateway keys, routing and usage.</p>
        </div>
        <form className="panel" onSubmit={submit} aria-label="Sign in">
          <div className="panel-body stack-sm">
            {error ? <Notice tone="danger">{error}</Notice> : null}
            <Field label="Email" htmlFor="email">
              <input id="email" type="email" autoComplete="email" required value={email} onChange={(e) => setEmail(e.target.value)} />
            </Field>
            <Field label="Password" htmlFor="password">
              <input id="password" type="password" autoComplete="current-password" required value={password} onChange={(e) => setPassword(e.target.value)} />
            </Field>
            <Button type="submit" variant="primary" disabled={pending}>
              {pending ? <><span className="spinner" /> Signing in…</> : "Sign in"}
            </Button>
          </div>
        </form>
        <div className="auth-divider" aria-hidden="true"><span>or</span></div>
        <GoogleSignInButton onCredential={handleGoogleCredential} onError={setError} pending={pending} />
        <p className="text-muted text-sm">
          New to Relay? <Link href="/register">Create an account</Link>. Read the <Link href="/terms">terms</Link> and{" "}
          <Link href="/privacy">privacy notice</Link>.
        </p>
      </div>
    </main>
  );
}
