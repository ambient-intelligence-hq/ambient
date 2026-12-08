import { redirect } from "next/navigation";
import { auth } from "@/app/(auth)/auth";

// For pages only admins use (settings, creating collections): anyone else is
// sent to the given page. The API routes behind these pages check the role too.
export async function requireAdminPage(fallback: string) {
  const session = await auth();
  if (session?.user?.role !== "admin") {
    redirect(fallback);
  }
}
