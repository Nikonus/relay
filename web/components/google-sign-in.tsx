"use client";

import Script from "next/script";
import { useEffect, useRef, useState } from "react";

type CredentialResponse = { credential?: string };
type GoogleIdentity = {
  accounts: {
    id: {
      initialize: (options: {
        client_id: string;
        callback: (response: CredentialResponse) => void;
      }) => void;
      renderButton: (
        element: HTMLElement,
        options: { theme: "outline"; size: "large"; shape: "rect"; text: "continue_with"; width: number }
      ) => void;
    };
  };
};

declare global {
  interface Window {
    google?: GoogleIdentity;
  }
}

type Props = {
  onCredential: (credential: string) => Promise<void>;
  onError: (message: string) => void;
};

export function GoogleSignInButton({ onCredential, onError }: Props) {
  const clientId = process.env.NEXT_PUBLIC_GOOGLE_CLIENT_ID;
  const buttonRef = useRef<HTMLDivElement>(null);
  const credentialHandler = useRef(onCredential);
  const errorHandler = useRef(onError);
  const [scriptReady, setScriptReady] = useState(false);

  useEffect(() => {
    credentialHandler.current = onCredential;
    errorHandler.current = onError;
  }, [onCredential, onError]);

  useEffect(() => {
    if (!scriptReady || !clientId || !window.google || !buttonRef.current) return;
    buttonRef.current.replaceChildren();
    window.google.accounts.id.initialize({
      client_id: clientId,
      callback: (response) => {
        if (!response.credential) {
          errorHandler.current("Google did not return a sign-in credential. Try again.");
          return;
        }
        void credentialHandler.current(response.credential).catch(() => {
          errorHandler.current("Google sign-in failed. Please try again.");
        });
      },
    });
    window.google.accounts.id.renderButton(buttonRef.current, {
      theme: "outline",
      size: "large",
      shape: "rect",
      text: "continue_with",
      width: 360,
    });
  }, [scriptReady, clientId]);

  if (!clientId) {
    return <p className="text-muted text-sm">Google sign-in will be available after the Google client ID is configured.</p>;
  }

  return (
    <div className="google-sign-in">
      <Script
        src="https://accounts.google.com/gsi/client"
        strategy="afterInteractive"
        onReady={() => setScriptReady(true)}
      />
      <div ref={buttonRef} aria-label="Continue with Google" />
    </div>
  );
}
