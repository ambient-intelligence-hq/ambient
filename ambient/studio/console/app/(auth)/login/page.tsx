import { connection } from "next/server";
import { Suspense } from "react";
import { accessMode, isGithubConfigured, safeNextPath } from "@/lib/access";
import { GithubSignIn } from "./github-sign-in";
import { LoginForm } from "./login-form";

// Read at request time: the same image serves every kind of install.
async function LoginForAccess({
  searchParams,
}: {
  searchParams: Promise<{ error?: string; next?: string }>;
}) {
  await connection();
  const mode = accessMode();
  if (mode === "github") {
    const { error, next } = await searchParams;
    return (
      <GithubSignIn
        configured={isGithubConfigured()}
        error={error}
        next={safeNextPath(next)}
      />
    );
  }
  return <LoginForm openAccess={mode === "open"} />;
}

export default function Page({
  searchParams,
}: {
  searchParams: Promise<{ error?: string; next?: string }>;
}) {
  return (
    <Suspense>
      <LoginForAccess searchParams={searchParams} />
    </Suspense>
  );
}
