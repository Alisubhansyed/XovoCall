"use client";

import Link from "next/link";
import { FormEvent, useState } from "react";
import { useRouter, useSearchParams } from "next/navigation";

type Mode = "login" | "signup" | "forgot" | "reset";

const copy = {
  login: ["Welcome back", "Sign in to continue to your workspace."],
  signup: ["Create your account", "Start building better customer conversations."],
  forgot: ["Reset password", "Enter your email and we’ll send a recovery link."],
  reset: ["Choose a new password", "Use at least 12 characters."],
} as const;

function cookie(name: string) {
  return decodeURIComponent(document.cookie.split("; ").find((item) => item.startsWith(`${name}=`))?.split("=").slice(1).join("=") || "");
}

export default function AuthForm({ mode }: { mode: Mode }) {
  const router = useRouter();
  const search = useSearchParams();
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState("");
  const [success, setSuccess] = useState(false);

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const form = new FormData(event.currentTarget);
    const password = String(form.get("password") || "");
    const confirmation = String(form.get("confirmation") || "");
    if ((mode === "signup" || mode === "reset") && password.length < 12) return setMessage("Password must be at least 12 characters.");
    if (mode === "signup" && password !== confirmation) return setMessage("Passwords do not match.");

    setBusy(true); setMessage(""); setSuccess(false);
    const endpoint = mode === "forgot" ? "/auth/forgot" : mode === "reset" ? "/auth/reset-password" : `/auth/${mode}`;
    const body: Record<string, string> = { email: String(form.get("email") || ""), password };
    if (mode === "signup") body.full_name = String(form.get("fullName") || "");
    try {
      const response = await fetch(endpoint, {
        method: "POST",
        headers: { "Content-Type": "application/json", ...(mode === "reset" ? { "X-CSRF-Token": cookie("voice_csrf") } : {}) },
        body: JSON.stringify(body),
      });
      const data = await response.json();
      if (!response.ok) throw new Error(data.error || "Something went wrong");
      if (mode === "forgot") { setSuccess(true); setMessage("If that account exists, a recovery email has been sent."); return; }
      if (data.status === "confirmation_required") { setSuccess(true); setMessage("Account created. Check your email to confirm it, then sign in."); return; }
      const requested = search.get("next");
      router.replace(mode === "login" && requested?.startsWith("/") && !requested.startsWith("//") ? requested : "/dashboard");
    } catch (error) {
      setMessage(error instanceof Error ? error.message : "Something went wrong");
    } finally { setBusy(false); }
  }

  return (
    <div className="authShell">
      <aside className="authBrand">
        <Link href="/" className="brand"><span className="brandMark">RX</span><span>RapidX AI</span></Link>
        <div className="authPitch"><div className="eyebrow"><span /> AI voice infrastructure</div><h2>Conversations that <em>move business forward.</em></h2><p>Build, launch, and monitor intelligent voice agents from one focused workspace.</p></div>
        <div className="authTrust"><span className="liveDot" /> Secure authentication powered by Supabase</div>
      </aside>
      <section className="authFormPanel">
        <form className="authCard" onSubmit={submit}>
          <div className="accentBar" /><h1>{copy[mode][0]}</h1><p>{copy[mode][1]}</p>
          {mode === "signup" && <Field label="Full name" name="fullName" type="text" placeholder="Your name" autoComplete="name" />}
          {mode !== "reset" && <Field label="Email address" name="email" type="email" placeholder="you@company.com" autoComplete="email" />}
          {mode !== "forgot" && <Field label={mode === "reset" ? "New password" : "Password"} name="password" type="password" placeholder={mode === "login" ? "Enter your password" : "At least 12 characters"} autoComplete={mode === "login" ? "current-password" : "new-password"} />}
          {mode === "signup" && <Field label="Confirm password" name="confirmation" type="password" placeholder="Repeat your password" autoComplete="new-password" />}
          <button className="authSubmit" disabled={busy}>{busy ? "Please wait…" : mode === "login" ? "Sign in" : mode === "signup" ? "Create account" : mode === "forgot" ? "Send recovery link" : "Update password"}</button>
          <div className={`formMessage ${success ? "success" : ""}`}>{message}</div>
          {mode === "login" && <><p className="formLink"><Link href="/forgot-password">Forgot password?</Link></p><p className="formLink">New here? <Link href="/signup">Create an account</Link></p></>}
          {mode === "signup" && <p className="formLink">Already registered? <Link href="/login">Sign in</Link></p>}
          {mode === "forgot" && <p className="formLink"><Link href="/login">Back to sign in</Link></p>}
        </form>
      </section>
    </div>
  );
}

function Field(props: { label: string; name: string; type: string; placeholder: string; autoComplete: string }) {
  const { label, ...inputProps } = props;
  return <label className="authField"><span>{label}</span><input required {...inputProps} /></label>;
}
