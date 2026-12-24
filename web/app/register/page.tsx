"use client";

import Link from "next/link";
import { useRouter } from "next/navigation";
import { useCallback, useState, type FormEvent } from "react";
import { ApiError, describeError, loginWithGoogle, register } from "@/lib/api";
import { Button, Field, Notice } from "@/components/ui";
import { GoogleSignInButton } from "@/components/google-sign-in";

export default function RegisterPage() {
  const router = useRouter();
  const [workspace, setWorkspace] = useState("");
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
      await register(email, password, workspace);
      router.replace("/");
    } catch (err) {
      if (err instanceof ApiError && err.status === 409) {
        setError("An account with this email already exists. Sign in instead.");
      } else if (err instanceof ApiError && err.status === 429) {
        setError("Too many registration attempts. Try again later.");
      } else {
        setError(describeError(err));
      }
    } finally {
      setPending(false);
    }
  }

  return (
    <main className="login-wrap" id="main">
      <div className="login-card stack">
        <div>
          <h1>Create your Relay workspace</h1>
          <p className="text-muted">
            Sign up directly. Your account gets its own isolated workspace.
          </p>
        </div>
        <form className="panel" onSubmit={submit} aria-label="Create account">
          <div className="panel-body stack-sm">
            {error ? <Notice tone="danger">{error}</Notice> : null}
            <Field label="Workspace name" htmlFor="workspace">
              <input id="workspace" type="text" autoComplete="organization" required minLength={2} maxLength={80} value={workspace} onChange={(e) => setWorkspace(e.target.value)} />
            </Field>
            <Field label="Email" htmlFor="email">
              <input id="email" type="email" autoComplete="email" required maxLength={254} value={email} onChange={(e) => setEmail(e.target.value)} />
            </Field>
            <Field label="Password (at least 12 characters)" htmlFor="password">
              <input id="password" type="password" autoComplete="new-password" required minLength={12} maxLength={256} value={password} onChange={(e) => setPassword(e.target.value)} />
            </Field>
            <Button type="submit" variant="primary" disabled={pending}>
              {pending ? <><span className="spinner" /> Creating workspace…</> : "Create account"}
            </Button>
          </div>
        </form>
        <div className="auth-divider" aria-hidden="true"><span>or</span></div>
        <GoogleSignInButton onCredential={handleGoogleCredential} onError={setError} pending={pending} />
        <p className="text-muted text-sm">
          Already have an account? <Link href="/login">Sign in</Link>. By creating an account, you agree to the <Link href="/terms">terms</Link> and acknowledge the <Link href="/privacy">privacy notice</Link>.
        </p>
      </div>
    </main>
  );
}
