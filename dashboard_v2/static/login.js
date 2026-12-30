import { initializeApp } from "https://www.gstatic.com/firebasejs/12.6.0/firebase-app.js";
import {
    initializeAuth, inMemoryPersistence, browserPopupRedirectResolver,
    GoogleAuthProvider, signInWithPopup, signOut
} from "https://www.gstatic.com/firebasejs/12.6.0/firebase-auth.js";

const button = document.getElementById("google-login");
const feedback = document.getElementById("feedback");
const app = initializeApp(JSON.parse(button.dataset.config));
const auth = initializeAuth(app, {
    persistence: inMemoryPersistence,
    popupRedirectResolver: browserPopupRedirectResolver
});
const provider = new GoogleAuthProvider();
provider.setCustomParameters({prompt: "select_account"});

const messages = {
    400: "Your sign-in request expired. Please try again.",
    401: "Firebase could not verify your sign-in. Please try again.",
    403: "This Google account does not have dashboard access.",
    503: "Sign-in is temporarily unavailable. Please try again."
};
const result = new URLSearchParams(location.search).get("result");
if (Object.hasOwn(messages, result)) feedback.textContent = messages[result];

button.disabled = false;
button.addEventListener("click", async () => {
    button.disabled = true;
    feedback.textContent = "Opening Google sign-in…";
    try {
        const {user} = await signInWithPopup(auth, provider);
        const credential = await user.getIdToken();
        const response = await fetch("/auth/google", {
            method: "POST",
            headers: {"Content-Type": "application/json", "X-Login-Challenge": button.dataset.challenge},
            body: JSON.stringify({credential})
        });
        window.location.replace(response.status === 204 ? "/" : "/login?result=" + response.status);
    } catch (error) {
        if (error.code === "auth/popup-closed-by-user") feedback.textContent = "Sign-in cancelled.";
        else if (error.code === "auth/popup-blocked") feedback.textContent = "Allow pop-ups for this site and try again.";
        else feedback.textContent = "Sign-in could not finish. Reload the page to try again.";
    } finally {
        await signOut(auth);
        button.disabled = false;
    }
});
