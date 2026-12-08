import { connection } from "next/server";
import { Suspense } from "react";
import { accessMode, isGithubConfigured } from "@/lib/access";
import { GithubSignIn } from "./github-sign-in";
import { LoginForm } from "./login-form";

// Read at request time: the same image serves every kind of install.
async function LoginForAccess({
  searchParams,
}: {
  searchParams: Promise<{ error?: string }>;
}) {
  await connection();
  const mode = accessMode();
  if (mode === "github") {
    const { error } = await searchParams;
    return <GithubSignIn configured={isGithubConfigured()} error={error} />;
  }
  return <LoginForm openAccess={mode === "open"} />;
}

export default function Page({
  searchParams,
}: {
  searchParams: Promise<{ error?: string }>;
}) {
  return (
    <Suspense>
      <LoginForAccess searchParams={searchParams} />
    </Suspense>
  );
}
