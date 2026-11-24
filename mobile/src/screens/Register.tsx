import { useRef, useState } from "react";
import { Keyboard, KeyboardAvoidingView, Pressable, StyleSheet, Text, TextInput, View } from "react-native";
import { SafeAreaView } from "react-native-safe-area-context";

import { errorMessage, request } from "../api";
import { useSession } from "../session";
import { Button, color, ErrorNote, Icon, Loading, Panel, ScreenScroll, styles } from "../ui";
import { useRemote } from "../useRemote";

interface RegistrationForm {
    checkout_key: string;
    consent_text: string;
    plan: { name: string; price: string; visits_per_year: number };
    questions: { key: string; label: string; choices: { value: string; label: string }[] }[];
}

function loadRegistration(signal: AbortSignal) {
    return request<RegistrationForm>("/auth/register", { signal });
}

export function Register() {
    const session = useSession();
    const registration = useRemote(loadRegistration);
    const form = registration.data;
    const [name, setName] = useState("");
    const [email, setEmail] = useState("");
    const [password, setPassword] = useState("");
    const [answers, setAnswers] = useState<Record<string, string>>({});
    const [consent, setConsent] = useState(false);
    const [error, setError] = useState<string | null>(null);
    const [busy, setBusy] = useState(false);
    const emailInput = useRef<TextInput>(null);
    const passwordInput = useRef<TextInput>(null);
    const submittedKey = useRef<string | null>(null);

    async function submit() {
        if (!form || busy) {
            return;
        }
        Keyboard.dismiss();
        if (!name.trim() || !email.trim() || !password) {
            setError("Enter your name, email address, and password.");
            return;
        }
        const unanswered = form.questions.find(question => !answers[question.key]);
        if (unanswered) {
            setError(`Choose an answer for “${unanswered.label}”`);
            return;
        }
        if (!consent) {
            setError("Confirm demo consent to create your account.");
            return;
        }

        const checkoutKey = submittedKey.current ?? form.checkout_key;
        submittedKey.current = checkoutKey;
        setBusy(true);
        setError(null);
        try {
            await session.register({
                ...answers, name, email, password, consent: "yes", checkout_key: checkoutKey,
            });
        } catch (failure) {
            setError(errorMessage(failure));
        } finally {
            setBusy(false);
        }
    }

    return (
        <SafeAreaView edges={["left", "right", "bottom"]} style={styles.screen}>
            <KeyboardAvoidingView behavior="padding" style={styles.screen}>
                <ScreenScroll keyboardShouldPersistTaps="handled">
                    <View style={local.intro}>
                        <Text accessibilityRole="header" style={styles.title}>Create your account</Text>
                        <Text style={styles.body}>Use fictional details. Your account works on the Lifelong website too.</Text>
                    </View>
                    {registration.error && <ErrorNote text={registration.error} onRetry={() => void registration.reload()} />}
                    {!form && !registration.error && <Loading label="Loading registration…" />}
                    {form && (
                        <>
                            <Panel style={local.group}>
                                <Text accessibilityRole="header" style={styles.sectionTitle}>Account details</Text>
                                <View style={styles.authField}>
                                    <Text style={styles.authLabel}>Full name</Text>
                                    <TextInput
                                        accessibilityLabel="Full name" value={name} onChangeText={setName}
                                        style={styles.authInput} autoComplete="name" maxLength={100} editable={!busy}
                                        returnKeyType="next" onSubmitEditing={() => emailInput.current?.focus()}
                                    />
                                </View>
                                <View style={styles.authField}>
                                    <Text style={styles.authLabel}>Email address</Text>
                                    <TextInput
                                        accessibilityLabel="Email address" value={email} onChangeText={setEmail}
                                        ref={emailInput} style={styles.authInput} autoComplete="email"
                                        autoCapitalize="none" autoCorrect={false} keyboardType="email-address"
                                        maxLength={254} editable={!busy} returnKeyType="next"
                                        onSubmitEditing={() => passwordInput.current?.focus()}
                                    />
                                </View>
                                <View style={styles.authField}>
                                    <Text style={styles.authLabel}>Password</Text>
                                    <TextInput
                                        accessibilityLabel="Password" value={password} onChangeText={setPassword}
                                        ref={passwordInput} style={styles.authInput} autoComplete="new-password"
                                        secureTextEntry maxLength={128} editable={!busy}
                                    />
                                    <Text style={styles.small}>Choose a demo-only password.</Text>
                                </View>
                            </Panel>
                            <Panel style={local.group}>
                                <Text accessibilityRole="header" style={styles.sectionTitle}>Intake</Text>
                                {form.questions.map(question => (
                                    <View key={question.key} style={styles.authField}>
                                        <Text style={styles.authLabel}>{question.label}</Text>
                                        {question.choices.map(choice => {
                                            const selected = answers[question.key] === choice.value;
                                            return (
                                                <Pressable
                                                    key={choice.value} accessibilityRole="radio"
                                                    accessibilityState={{ checked: selected, disabled: busy }}
                                                    disabled={busy}
                                                    onPress={() => setAnswers(previous => ({ ...previous, [question.key]: choice.value }))}
                                                    style={[local.option, selected && local.selected]}
                                                >
                                                    <View style={[local.radio, selected && local.radioSelected]} />
                                                    <Text style={local.optionText}>{choice.label}</Text>
                                                </Pressable>
                                            );
                                        })}
                                    </View>
                                ))}
                            </Panel>
                            <Panel style={local.group}>
                                <Text accessibilityRole="header" style={styles.sectionTitle}>{form.plan.name}</Text>
                                <Text style={local.price}>{form.plan.price} per year</Text>
                                <Text style={styles.body}>{form.plan.visits_per_year} draw center visits per year.</Text>
                                <Text style={styles.small}>Checkout is simulated. No payment details are needed.</Text>
                                <Pressable
                                    accessibilityRole="checkbox" accessibilityState={{ checked: consent, disabled: busy }}
                                    disabled={busy} onPress={() => setConsent(value => !value)}
                                    style={[local.option, consent && local.selected]}
                                >
                                    <View style={[local.check, consent && local.checked]}>
                                        {consent && <Icon name="checkmark" size={13} tint={color.surface} />}
                                    </View>
                                    <Text style={local.optionText}>{form.consent_text}</Text>
                                </Pressable>
                                {error && <ErrorNote text={error} />}
                                <Button
                                    label={busy ? "Creating account…" : "Create account"}
                                    icon="arrow.right" busy={busy} onPress={() => void submit()}
                                />
                            </Panel>
                        </>
                    )}
                </ScreenScroll>
            </KeyboardAvoidingView>
        </SafeAreaView>
    );
}

const local = StyleSheet.create({
    intro: { gap: 6 },
    group: { gap: 12 },
    price: { color: color.ink, fontFamily: "Georgia", fontSize: 27 },
    option: {
        minHeight: 45, flexDirection: "row", alignItems: "center", gap: 9, padding: 10,
        borderRadius: 10, borderWidth: 1, borderColor: color.line,
    },
    selected: { backgroundColor: color.sage, borderColor: color.forest },
    radio: { width: 18, height: 18, borderRadius: 9, borderWidth: 1, borderColor: color.muted },
    radioSelected: { borderWidth: 5, borderColor: color.forest },
    check: {
        width: 18, height: 18, borderRadius: 4, borderWidth: 1, borderColor: color.muted,
        alignItems: "center", justifyContent: "center",
    },
    checked: { backgroundColor: color.forest, borderColor: color.forest },
    optionText: { flex: 1, color: color.ink, fontSize: 14, lineHeight: 19 },
});
