import type { Metadata } from "next";
import "./styles.css";

export const metadata: Metadata = {
  title: "ForgeFlow — AI engineering workflows",
  description: "Turn repository tasks into reviewed, tested pull requests.",
};

export default function RootLayout({ children }: Readonly<{ children: React.ReactNode }>) {
  return <html lang="en"><body>{children}</body></html>;
}
