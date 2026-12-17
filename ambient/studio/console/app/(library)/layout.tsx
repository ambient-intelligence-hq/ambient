import { cookies } from "next/headers";
import { Suspense } from "react";
import { Toaster } from "sonner";
import { AppSidebar } from "@/components/chat/app-sidebar";
import { SidebarInset, SidebarProvider } from "@/components/ui/sidebar";
import { jobsAllowed } from "@/lib/access";
import { legalLinksOn } from "@/lib/legal";
import { auth } from "../(auth)/auth";

// Layout for the video-index pages (Library, a collection, Search): the app
// sidebar without the chat shell. The chat pages keep their own layout in (chat).
export default function LibraryLayout({
  children,
}: {
  children: React.ReactNode;
}) {
  return (
    <Suspense fallback={<div className="flex h-dvh bg-sidebar" />}>
      <LibraryShell>{children}</LibraryShell>
    </Suspense>
  );
}

async function LibraryShell({ children }: { children: React.ReactNode }) {
  const [session, cookieStore] = await Promise.all([auth(), cookies()]);
  const isCollapsed = cookieStore.get("sidebar_state")?.value !== "true";

  return (
    <SidebarProvider defaultOpen={!isCollapsed}>
      <AppSidebar
        legalLinks={legalLinksOn()}
        showJobs={jobsAllowed(session?.user?.role)}
        user={session?.user}
      />
      <SidebarInset className="min-h-dvh bg-sidebar">
        <Toaster
          position="top-center"
          theme="system"
          toastOptions={{
            className:
              "!bg-card !text-foreground !border-border/50 !shadow-[var(--shadow-float)]",
          }}
        />
        {children}
      </SidebarInset>
    </SidebarProvider>
  );
}
