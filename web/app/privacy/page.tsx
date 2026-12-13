import Link from "next/link";

export const metadata = { title: "Privacy notice | Relay" };

export default function Privacy() {
  return (
    <main className="legal" id="main">
      <h1>Privacy notice</h1>
      <p>Last updated 8 December 2026. This is a portfolio project, not a commercial service, and this notice describes what the software actually does. It is not legal advice and has not been reviewed by a lawyer.</p>

      <h2>What is stored</h2>
      <ul>
        <li><strong>Account data:</strong> your email address and a password hash (Argon2). Accounts are created by the operator.</li>
        <li><strong>Sessions:</strong> a hash of your session token and CSRF token, the workspace, and an expiry time. The token itself lives only in your browser cookie.</li>
        <li><strong>API keys:</strong> a short prefix, a keyed hash, scopes, limits and timestamps. The full key is shown once and never stored.</li>
        <li><strong>Request records:</strong> for every gateway request, metadata only: request ID, time, API key ID, model alias, chosen provider and model, status, error code, token counts, estimated cost, timings and the list of provider attempts.</li>
        <li><strong>Audit events:</strong> who signed in, created or revoked a key, changed a provider, policy, price or member role, and whether it succeeded. Failed sign-ins are recorded with a one-way hash of the email, not the email itself.</li>
        <li><strong>Benchmark data (only if you use the lab):</strong> datasets of prompts, run settings, per-result metadata, optionally captured response text, and ratings.</li>
        <li><strong>Configuration:</strong> provider names, the names of server environment variables that hold provider credentials (never their values), routing policies and pricing entries.</li>
      </ul>

      <h2>What is not stored</h2>
      <p>Outside the benchmark lab described below, prompts and model responses are not written to the database, usage records, audit events or logs. Passwords, API keys and provider credentials are never logged or returned by the API after creation.</p>

      <h2>Benchmark lab: the exception</h2>
      <p>The benchmark lab stores text you choose to put there. A <strong>dataset</strong> is a list of prompts you write; it is stored in plaintext in your workspace until you delete it. A benchmark <strong>run</strong> stores each result's metadata (timings, token counts, estimated cost, outcome). A run stores the response <strong>text</strong> only if you tick "Capture outputs" when starting it, so that you can rate it, and it stays until you delete the run. Human ratings are stored with the rating user's ID. Do not put confidential or personal data in a dataset. Benchmark requests go to your configured providers like any other request, so the provider-processing notice above applies to them too. Deleting a run removes its results and captured outputs; deleting a dataset removes its prompts.</p>

      <h2>Prompts and external providers</h2>
      <p>When you send a request, its content is forwarded to the provider configured for that model alias, such as Groq or OpenRouter. That provider processes and may retain the content under its own terms and privacy policy, which can include free-tier terms that allow data use. Check the provider's terms before sending anything. Do not send confidential or personal data through a demo deployment.</p>

      <h2>Network data</h2>
      <p>Your IP address is used in memory (or in the configured Redis counter store) to rate limit sign-in attempts and expires with the rate-limit window. It is not written to the database. The hosting platform may keep its own access logs.</p>

      <h2>Cookies</h2>
      <p>One cookie, <code>relay_session</code>, keeps you signed in. It is HttpOnly, SameSite=Strict and Secure on HTTPS. There is no analytics or advertising tracking.</p>

      <h2>Retention and deletion</h2>
      <p>Benchmark datasets, runs and captured outputs can be deleted by workspace admins in the console. Sessions expire after a fixed time and expired rows are removed by an operator command. Request records and audit events are kept until the operator deletes them; there is no automatic retention schedule yet. To have your account or workspace data deleted, contact the operator of the deployment you use.</p>

      <h2>Demo data</h2>
      <p>A workspace marked as a demo contains synthetic records and no real user data.</p>
      <p><Link href="/terms">Terms of service</Link> · <Link href="/login">Back to sign in</Link></p>
    </main>
  );
}
