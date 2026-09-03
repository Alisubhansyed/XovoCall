import { Suspense } from "react";
import AuthForm from "@/components/AuthForm";
import "../auth.css";
export default function LoginPage(){return <Suspense><AuthForm mode="login" /></Suspense>}
