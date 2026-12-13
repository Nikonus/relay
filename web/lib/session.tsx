"use client";

import { createContext, useContext } from "react";
import type { Me } from "./api";

export const SessionContext = createContext<Me | null>(null);

export function useSession(): Me {
  const me = useContext(SessionContext);
  if (!me) throw new Error("useSession must be used inside the authenticated shell");
  return me;
}

const RANK = { viewer: 1, admin: 2, owner: 3 } as const;

export function hasRole(role: Me["role"], minimum: Me["role"]): boolean {
  return RANK[role] >= RANK[minimum];
}
