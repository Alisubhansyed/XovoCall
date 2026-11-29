import { Suspense } from "react";
import AuthForm from "@/components/AuthForm";
import "../auth.css";
export default function ForgotPage(){return <Suspense><AuthForm mode="forgot" /></Suspense>}
