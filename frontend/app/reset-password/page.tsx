import { Suspense } from "react";
import AuthForm from "@/components/AuthForm";
import "../auth.css";
export default function ResetPage(){return <Suspense><AuthForm mode="reset" /></Suspense>}
