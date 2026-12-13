import Link from "next/link";

export const metadata = { title: "Terms of service | Relay" };

export default function Terms() {
  return (
    <main className="legal" id="main">
      <h1>Terms of service</h1>
      <p>Last updated 8 December 2026. These terms describe a portfolio project. They have not been reviewed by a lawyer and do not claim legal compliance.</p>

      <h2>What Relay is</h2>
      <p>Relay is a self-hostable gateway that forwards chat requests to model providers you configure, with API keys, limits, routing and usage records. This deployment, if you are using one, is a demonstration run by an individual developer.</p>

      <h2>No service commitments</h2>
      <p>There is no service level agreement, no uptime promise and no support commitment. The demo may be slow to start, restart, reset its data or be shut down without notice. Do not depend on it for production work.</p>

      <h2>Your responsibilities</h2>
      <ul>
        <li>Keep your sign-in credentials and API keys secret. Revoke a key you think was exposed.</li>
        <li>Use the gateway only with content you are allowed to send to the providers you configure.</li>
        <li>Do not send confidential, regulated or personal data. Providers process prompts under their own terms and Relay cannot control that.</li>
        <li>Do not use the service to attack, overload or probe other systems, or to generate content that breaks the terms of the providers behind it.</li>
      </ul>

      <h2>Costs and billing</h2>
      <p>Relay does not charge money and has no billing system. Cost figures in the console are estimates computed from prices entered by the workspace. They are not invoices and may differ from what a provider charges you.</p>

      <h2>Benchmarks</h2>
      <p>Benchmark runs send real requests to your configured providers and can incur real cost. Estimated spend is capped by the ceiling you set, but requests already in flight when it is reached still complete, and models without a price entry count as zero. Results describe behaviour on your dataset only and do not establish that one model is better than another.</p>

      <h2>Providers</h2>
      <p>Requests are forwarded to third-party model providers. Their availability, output quality, limits and terms are outside the control of this project. A provider may reject or filter content, and Relay will not route around those safeguards.</p>

      <h2>Demo data</h2>
      <p>A workspace marked as a demo contains synthetic sample data. It does not represent real customers or traffic.</p>

      <h2>Liability</h2>
      <p>The software and any hosted demo are provided as is, without warranties. To the extent the law allows, the operator is not liable for losses arising from its use.</p>

      <h2>Changes</h2>
      <p>These terms may change. Material changes will be reflected in the date above.</p>
      <p><Link href="/privacy">Privacy notice</Link> · <Link href="/login">Back to sign in</Link></p>
    </main>
  );
}
