import { NextRequest, NextResponse } from "next/server";
import { getNeonSql } from "@/lib/neon";

export const dynamic = "force-dynamic";

export async function GET(request: NextRequest) {
  if (process.env.NODE_ENV === "production") {
    const expectedToken = process.env.ADMIN_HEALTH_TOKEN?.trim();
    const providedToken = request.headers.get("x-admin-token")?.trim();
    if (!expectedToken || !providedToken || providedToken !== expectedToken) {
      return NextResponse.json(
        { status: "forbidden", detail: "Health diagnostic endpoint is restricted in production." },
        { status: 403 }
      );
    }
  }

  try {
    const sql = getNeonSql();
    const result = await sql`SELECT NOW() as current_time;`;

    return NextResponse.json({
      status: "healthy",
      service: "neon-postgres",
      branch: process.env.NEON_BRANCH || "production",
      checkedAt: result[0]?.current_time ?? new Date().toISOString(),
    });
  } catch {
    return NextResponse.json(
      {
        status: "unhealthy",
        service: "neon-postgres",
        error: "Database connectivity check failed.",
      },
      { status: 500 }
    );
  }
}
