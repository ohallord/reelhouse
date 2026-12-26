// Views (hash routes) only admins may open.
window.ADMIN_ONLY_VIEWS = ['admin', 'paths', 'users', 'playback', 'cleanup', 'transcode', 'downloads', 'duplicates', 'modules', 'logs'];

// With no TMDb key only an admin can fix the pages that depend on it, so everyone else loses their tabs.
window.applyTmdbNav = function(isAdmin) {
    const hide = window.tmdbConfigured === false && !isAdmin;
    ['nav-upcoming', 'nav-trending'].forEach(id => {
        const el = document.getElementById(id);
        if (el) el.style.display = hide ? 'none' : '';
    });
};

// Views belonging to a switchable module (keys mirror media_manager/features.py).
window.FEATURE_VIEWS = { transcode: 'transcode', cleanup: 'cleanup', duplicates: 'cleanup', playback: 'playback', downloads: 'downloads' };

// Effective feature map from GET /api/v1/features; null until loaded (everything counts as on).
window.features = null;
window.tmdbConfigured = null;  // null until /api/v1/features answers
window.featureEnabled = function(key) {
    return !window.features || window.features[key] !== false;
};
window.loadFeatures = async function() {
    try {
        const res = await fetch('/api/v1/features');
        if (!res.ok) throw new Error('features unavailable');
        const data = await parseApiJson(res);
        window.features = data.features || null;
        window.featureInfo = data;
        window.tmdbConfigured = typeof data.tmdb_configured === 'boolean' ? data.tmdb_configured : null;
    } catch (err) {
        window.features = null;  // fail open: the API still enforces every flag
        window.tmdbConfigured = null;
    }
};

// Views gated on a permission bit instead of the admin role (bits mirror media_manager/permissions.py).
window.PERMISSION_VIEWS = { 'requests-admin': 4 };  // MANAGE_REQUESTS

function currentViewId() {
    return (location.hash || '').replace('#', '').split(/[/?]/)[0] || 'inventory';
}

window.isAdminUser = function() {
    return !!(window.currentUser && window.currentUser.role === 'admin');
};

// True for admins (who hold every permission) and for users whose /auth/me bitmask has `bit`.
window.hasPermission = function(bit) {
    const u = window.currentUser;
    if (!u) return false;
    if (u.role === 'admin') return true;
    return (((u.permissions | 0) & bit) === bit);
};

// Auth & Session Management JS
window.currentUser = null;

async function checkSession() {
    try {
        const res = await fetch('/api/v1/auth/me');
        if (!res.ok) throw new Error('Not logged in');
        const data = await parseApiJson(res);
        if (!data.user) throw new Error('Not logged in');
        window.currentUser = data.user;
        await window.loadFeatures();
        updateUserUI();
        closeAuthModal(); // Close modal if session is valid!
        if (data.user.must_change_password) {
            window.showForcedPasswordChangeModal();
        } else {
            announceSessionReady();
            if (data.user.totp_enrol_required && location.hash !== '#account') location.hash = '#account';
        }
    } catch (err) {
        window.currentUser = null;
        updateUserUI();
        openAuthModal(true); // Force login (hides close button)
    }
}

// App data loads wait for this event so nothing fires (and 401s) behind the forced password change.
function announceSessionReady() {
    window.sessionReady = true;
    document.dispatchEvent(new CustomEvent('mm:session-ready'));
}

// Mirrors the server rule in api/auth.py (new password: at least 10 characters).
const MIN_PASSWORD_LENGTH = 10;

function updateUserUI() {
    const appContainer = document.querySelector('.app-container');
    const displayName = document.getElementById('user-display-name');
    const authBtn = document.getElementById('auth-action-btn');

    if (window.currentUser) {
        if (appContainer) appContainer.style.display = 'flex';
        if (displayName) {
            displayName.innerHTML = escapeHtml(window.currentUser.username) + ' (' + escapeHtml(window.currentUser.role) + ')';
        }
        if (authBtn) {
            authBtn.textContent = 'Logout';
            authBtn.onclick = handleLogout;
        }
    } else {
        if (appContainer) appContainer.style.display = 'none';
        if (displayName) displayName.textContent = 'Guest';
        if (authBtn) {
            authBtn.textContent = 'Login';
            authBtn.onclick = () => openAuthModal(true);
        }
    }

    // Admin-only pages: hidden from the nav for everyone else, and bounced
    // to Inventory if reached by URL. The APIs behind them are admin-only too.
    const isAdmin = !!(window.currentUser && window.currentUser.role === 'admin');
    // Until a forced password change succeeds, no view is opened and no app data is fetched.
    const holdNav = !!(window.currentUser && window.currentUser.must_change_password);
    document.querySelectorAll('.admin-only').forEach(el => { el.style.display = isAdmin ? 'flex' : 'none'; });
    // Permission-gated entries (data-perm="<bit>"): shown to admins and holders of that bit.
    document.querySelectorAll('[data-perm]').forEach(el => {
        el.style.display = window.hasPermission(parseInt(el.dataset.perm, 10)) ? 'flex' : 'none';
    });
    const view = currentViewId();
    const permBit = window.PERMISSION_VIEWS[view];
    if (permBit && window.currentUser) {
        if (!window.hasPermission(permBit)) {
            location.hash = '#inventory';
        } else if (!holdNav && typeof navigateTo === 'function') {
            navigateTo(view);
        }
    }
    window.applyTmdbNav(isAdmin);
    // Switched-off modules: hide their nav links and cards, and leave their views.
    document.querySelectorAll('[data-feature]').forEach(el => {
        if (!window.featureEnabled(el.dataset.feature)) el.style.display = 'none';
        else if (!el.classList.contains('admin-only')) el.style.display = '';
    });
    // Help written for operators is hidden from everyone else.
    document.querySelectorAll('[data-help-admin]').forEach(el => {
        if (!isAdmin) el.style.display = 'none';
        else if (window.featureEnabled(el.dataset.feature || '')) el.style.display = '';
    });
    // A sub-nav group with every link switched off disappears with them.
    document.querySelectorAll('.subnav-group').forEach(group => {
        const links = Array.from(group.querySelectorAll('a'));
        group.hidden = links.length > 0 && links.every(a => a.style.display === 'none');
    });
    const viewFeature = window.FEATURE_VIEWS[view];
    if (viewFeature && !window.featureEnabled(viewFeature)) location.hash = '#inventory';
    if (!holdNav && window.refreshRequestsBadge) window.refreshRequestsBadge();
    // Library rescans are admin-only (POST /inventory/scan).
    const rescanBtn = document.getElementById('rescan-btn');
    if (rescanBtn) rescanBtn.style.display = (isAdmin && view === 'inventory') ? '' : 'none';
    if (window.ADMIN_ONLY_VIEWS.includes(view)) {
        if (!isAdmin) {
            location.hash = '#inventory';
        } else if (!holdNav && typeof navigateTo === 'function') {
            navigateTo(view);  // the first navigation ran before we knew the user was an admin
        }
    }
}

function openAuthModal(force = false) {
    const modal = document.getElementById('auth-modal');
    if (modal) {
        modal.style.display = 'flex';
        const closeBtn = document.getElementById('close-auth-modal');
        if (closeBtn) {
            closeBtn.style.display = force ? 'none' : 'block';
        }
    }
}

function closeAuthModal() {
    if (!window.currentUser) {
        showToast('You must log in to view the dashboard.');
        return;
    }
    const modal = document.getElementById('auth-modal');
    if (modal) modal.style.display = 'none';
}

async function handleLogout() {
    await fetch('/api/v1/auth/logout', { method: 'POST' });
    window.currentUser = null;
    window.features = null;
    updateUserUI();
    showToast('Logged out successfully.');
    checkSession(); // Force log in modal again
}

window.openChangePasswordModal = async function() {
    if (!window.currentUser) {
        showToast('Please log in first.');
        openAuthModal();
        return;
    }
    const currentPassword = prompt('Enter your current password:');
    if (!currentPassword) return;
    const newPassword = prompt('Enter your new password:');
    if (!newPassword || !newPassword.trim()) return;

    try {
        const res = await fetch('/api/v1/auth/change-password', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ current_password: currentPassword, new_password: newPassword.trim() })
        });
        if (!res.ok) {
            const data = await parseApiJson(res);
            throw new Error(data.detail || 'Failed to change password');
        }
        showToast('Your password has been changed successfully!');
    } catch (err) {
        showToast(err.message);
    }
};

window.showForcedPasswordChangeModal = function() {
    if (document.getElementById('forced-pwd-change-modal')) return; // already showing

    const modal = document.createElement('div');
    modal.id = 'forced-pwd-change-modal';
    modal.className = 'shelf-dialog';

    modal.innerHTML = `
        <div class="section-card" style="width: 100%; max-width: 420px; padding: 2rem; border: 1px solid var(--border-color); text-align: left; box-shadow: none;">
            <h3 style="margin-top: 0; margin-bottom: 0.75rem; font-size: 1.3rem; display: flex; align-items: center; gap: 8px;">🔒 Password Reset Required</h3>
            <p style="font-size: 0.82rem; color: var(--text-secondary); margin-bottom: 1.25rem;">
                An administrator set or reset this account's password. You must choose a new password before continuing.
            </p>
            <form id="forced-pwd-change-form">
                <div style="margin-bottom: 12px;">
                    <label for="fpc-current" style="font-size: 0.78rem; font-weight: 600; color: var(--text-secondary); display: block; margin-bottom: 4px;">Current (Temporary) Password</label>
                    <input type="password" id="fpc-current" name="current-password" autocomplete="current-password" required class="search-input" style="width: 100%; padding: 8px 12px; font-size: 0.88rem; border: 1px solid var(--border-color); color: var(--text-primary);">
                </div>
                <div style="margin-bottom: 12px;">
                    <label for="fpc-new" style="font-size: 0.78rem; font-weight: 600; color: var(--text-secondary); display: block; margin-bottom: 4px;">New Password</label>
                    <div style="position: relative; display: flex; align-items: center;">
                        <input type="password" id="fpc-new" name="new-password" autocomplete="new-password" required class="search-input" style="width: 100%; padding: 8px 12px; padding-right: 2.5rem; font-size: 0.88rem; border: 1px solid var(--border-color); color: var(--text-primary);">
                        <button type="button" class="auth-eye-btn" aria-label="Show password" onclick="window.togglePasswordVisibility('fpc-new', this)">👁️</button>
                    </div>
                    <p id="fpc-hint" class="muted" style="font-size: 0.78rem; margin: 4px 0 0;">At least ${MIN_PASSWORD_LENGTH} characters.</p>
                </div>
                <div style="margin-bottom: 1.25rem;">
                    <label for="fpc-confirm" style="font-size: 0.78rem; font-weight: 600; color: var(--text-secondary); display: block; margin-bottom: 4px;">Confirm New Password</label>
                    <input type="password" id="fpc-confirm" name="confirm-password" autocomplete="new-password" required class="search-input" style="width: 100%; padding: 8px 12px; font-size: 0.88rem; border: 1px solid var(--border-color); color: var(--text-primary);">
                </div>
                <div style="display: flex; justify-content: flex-end;">
                    <button type="submit" class="btn btn-primary" style="padding: 8px 22px; font-size: 0.85rem;">Set New Password</button>
                </div>
            </form>
        </div>
    `;

    document.body.appendChild(modal);

    modal.querySelector('#forced-pwd-change-form').onsubmit = async (e) => {
        e.preventDefault();
        const currentPassword = modal.querySelector('#fpc-current').value;
        const newPassword = modal.querySelector('#fpc-new').value.trim();
        const confirmPassword = modal.querySelector('#fpc-confirm').value.trim();
        if (newPassword.length < MIN_PASSWORD_LENGTH) {
            showToast(`New password must be at least ${MIN_PASSWORD_LENGTH} characters.`);
            return;
        }
        if (newPassword !== confirmPassword) {
            showToast('The two new passwords do not match.');
            return;
        }

        try {
            const res = await fetch('/api/v1/auth/change-password', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ current_password: currentPassword, new_password: newPassword })
            });
            if (!res.ok) {
                const data = await parseApiJson(res);
                throw new Error(data.detail || 'Failed to change password');
            }
            if (window.currentUser) window.currentUser.must_change_password = false;
            modal.remove();
            updateUserUI();  // opens the view now that the change is done
            announceSessionReady();
            showToast('Your password has been updated.');
        } catch (err) {
            showToast(err.message);
        }
    };
};

document.addEventListener('DOMContentLoaded', () => {
    const sessionChecked = checkSession();

    const loginForm = document.getElementById('login-form');
    const closeBtn = document.getElementById('close-auth-modal');

    if (closeBtn) closeBtn.addEventListener('click', closeAuthModal);

    const step = document.getElementById('login-2fa-step');
    const codeInput = document.getElementById('login-2fa-code');
    const codeError = document.getElementById('login-2fa-error');
    let pendingTempToken = null;
    let pendingMethod = 'email';   // 'email' | 'totp' | 'recovery'
    let pendingEnrol = false;
    const recoveryBtn = document.getElementById('login-2fa-recovery');

    // Authenticator app codes are numeric and six digits; recovery codes are text.
    function setCodeMode(mode) {
        pendingMethod = mode;
        const hint = document.getElementById('login-2fa-hint');
        if (mode === 'recovery') {
            codeInput.removeAttribute('pattern');
            codeInput.setAttribute('inputmode', 'text');
            codeInput.setAttribute('autocomplete', 'off');
            codeInput.maxLength = 16;
            if (hint) hint.textContent = 'Enter one of your recovery codes. Each works once.';
            if (recoveryBtn) recoveryBtn.textContent = 'Use the app code instead';
        } else {
            codeInput.setAttribute('pattern', '[0-9]*');
            codeInput.setAttribute('inputmode', 'numeric');
            codeInput.setAttribute('autocomplete', 'one-time-code');
            codeInput.maxLength = 6;
            if (hint && mode === 'totp') hint.textContent = 'Enter the 6-digit code from your authenticator app.';
            if (recoveryBtn) recoveryBtn.textContent = 'Use a recovery code';
        }
        codeInput.value = '';
    }

    function showCodeError(msg) {
        if (!codeError) return;
        codeError.textContent = msg || '';
        codeError.hidden = !msg;
    }

    function showSecondStep(data) {
        pendingTempToken = data.temp_token;
        const method = String(data.two_factor_method || '').toLowerCase();
        const hint = document.getElementById('login-2fa-hint');
        if (recoveryBtn) recoveryBtn.hidden = method !== 'totp';
        if (method === 'totp') {
            setCodeMode('totp');
        } else {
            setCodeMode('email');
            if (hint) hint.textContent = `A code was sent via ${method || 'your verification method'}. Enter it below.`;
        }
        loginForm.hidden = true;
        step.hidden = false;
        showCodeError('');
        if (codeInput) { codeInput.value = ''; codeInput.focus(); }
    }

    function backToPassword() {
        pendingTempToken = null;
        pendingMethod = 'email';
        step.hidden = true;
        loginForm.hidden = false;
        showCodeError('');
        const pw = document.getElementById('login-password');
        if (pw) { pw.value = ''; pw.focus(); }
    }

    async function finishLogin(user, enrolRequired) {
        window.currentUser = user;
        if (enrolRequired) user.totp_enrol_required = true;
        await window.loadFeatures();
        updateUserUI();
        closeAuthModal();
        if (user.must_change_password) {
            window.showForcedPasswordChangeModal();
        } else {
            announceSessionReady();
            showToast(`Welcome back, ${user.username}!`);
            if (enrolRequired) {
                showToast('Set up an authenticator app to keep using admin tools.');
                location.hash = '#account';
            }
        }
    }

    // One request at a time: a second login would email a second code that the page does not hold.
    let signingIn = false;

    async function submitSecondStep() {
        if (signingIn) return;
        const code = (codeInput.value || '').trim();
        if (!code) { showCodeError('Enter the code.'); return; }
        signingIn = true;
        try {
            const res = await fetch('/api/v1/auth/verify-2fa', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ temp_token: pendingTempToken, code, method: pendingMethod })
            });
            const data = await parseApiJson(res);
            if (!res.ok) throw new Error(data.detail || '2FA verification failed');
            if (!data || !data.user) throw new Error('Verification succeeded but user details are missing.');
            backToPassword();
            await finishLogin(data.user, !!data.totp_enrol_required);
        } catch (err) {
            showCodeError(err.message);
            if (pendingMethod !== 'recovery') { codeInput.value = ''; codeInput.focus(); }
        } finally {
            signingIn = false;
        }
    }

    if (step) {
        const back = document.getElementById('login-2fa-back');
        if (back) back.addEventListener('click', backToPassword);
        // Submit fires on Enter inside the code field.
        step.addEventListener('submit', (e) => { e.preventDefault(); submitSecondStep(); });
        if (recoveryBtn) {
            recoveryBtn.addEventListener('click', () => {
                setCodeMode(pendingMethod === 'recovery' ? 'totp' : 'recovery');
                showCodeError('');
                codeInput.focus();
            });
        }
        // An app or SMS autofill fills six digits: send them without another tap.
        codeInput.addEventListener('input', () => {
            if (pendingMethod === 'recovery') return;
            if (/^\d{6}$/.test(codeInput.value.trim())) submitSecondStep();
        });
    }

    if (loginForm) {
        loginForm.addEventListener('submit', async (e) => {
            e.preventDefault();
            if (signingIn) return;
            signingIn = true;
            const username = document.getElementById('login-username').value;
            const password = document.getElementById('login-password').value;

            try {
                const res = await fetch('/api/v1/auth/login', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ username, password })
                });
                const data = await parseApiJson(res);
                if (!res.ok) throw new Error(data.detail || 'Login failed');

                if (data.status === 'requires_2fa') {
                    showSecondStep(data);
                } else if (data && data.user) {
                    await finishLogin(data.user, !!data.totp_enrol_required);
                } else {
                    throw new Error('Login succeeded but user details are missing.');
                }
            } catch (err) {
                showToast(err.message);
            } finally {
                signingIn = false;
            }
        });
    }

    // Sign in with Plex: the button only shows when an admin turned it on and Plex is set up.
    const plexBtn = document.getElementById('plex-login-btn');
    let plexTimer = null;
    function stopPlexPolling() {
        if (plexTimer) { clearTimeout(plexTimer); plexTimer = null; }
        if (plexBtn) { plexBtn.disabled = false; plexBtn.textContent = 'Sign in with Plex'; }
    }
    async function pollPlex(pinId, popup, deadline) {
        if (Date.now() > deadline) { stopPlexPolling(); showToast('The Plex sign-in timed out. Try again.'); return; }
        try {
            const res = await fetch('/api/v1/auth/plex/pin/' + encodeURIComponent(pinId));
            const data = await parseApiJson(res);
            if (!res.ok) throw new Error((data && data.detail) || 'Plex sign-in failed');
            if (data.status === 'pending') {
                plexTimer = setTimeout(() => pollPlex(pinId, popup, deadline), 2000);
                return;
            }
            stopPlexPolling();
            if (popup && !popup.closed) popup.close();
            if (data.status === 'requires_2fa') {
                showSecondStep(data);
            } else if (data.user) {
                await finishLogin(data.user, !!data.totp_enrol_required);
            } else {
                throw new Error('Plex sign-in succeeded but user details are missing.');
            }
        } catch (err) {
            stopPlexPolling();
            if (popup && !popup.closed) popup.close();
            showToast(err.message);
        }
    }
    if (plexBtn) {
        fetch('/api/v1/auth/providers').then(parseApiJson).then(p => {
            plexBtn.hidden = !(p && p.plex === true);
        }).catch(() => { plexBtn.hidden = true; });
        plexBtn.addEventListener('click', async () => {
            // Open the window inside the click so pop-up blockers allow it, then point it at plex.tv.
            const popup = window.open('', '_blank');
            if (popup) popup.opener = null;
            plexBtn.disabled = true;
            plexBtn.textContent = 'Waiting for Plex...';
            try {
                const res = await fetch('/api/v1/auth/plex/pin', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ purpose: 'login' })
                });
                const data = await parseApiJson(res);
                if (!res.ok) throw new Error((data && data.detail) || 'Plex sign-in failed');
                if (!popup) { showToast('Allow pop-ups for this site to sign in with Plex.'); stopPlexPolling(); return; }
                popup.location = data.auth_url;
                pollPlex(data.pin_id, popup, Date.now() + (data.expires_in || 900) * 1000);
            } catch (err) {
                if (popup) popup.close();
                stopPlexPolling();
                showToast(err.message);
            }
        });
    }

    // Sign in with Jellyfin / Emby: the buttons only show when an admin turned them on. They use the
    // username and password typed in the form above, which the portal passes to the media server once.
    // Nothing is kept: the fields are cleared as soon as the answer is back.
    ['jellyfin', 'emby'].forEach(function (provider) {
        const btn = document.getElementById(provider + '-login-btn');
        if (!btn) return;
        const label = provider === 'emby' ? 'Emby' : 'Jellyfin';
        fetch('/api/v1/auth/providers').then(parseApiJson).then(p => {
            btn.hidden = !(p && p[provider] === true);
        }).catch(() => { btn.hidden = true; });
        btn.addEventListener('click', async () => {
            const username = document.getElementById('login-username').value.trim();
            const password = document.getElementById('login-password').value;
            if (!username || !password) { showToast('Enter your ' + label + ' username and password above first.'); return; }
            btn.disabled = true;
            try {
                const res = await fetch('/api/v1/auth/' + provider + '/login', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ username: username, password: password })
                });
                const data = await parseApiJson(res);
                document.getElementById('login-password').value = '';
                if (!res.ok) throw new Error((data && data.detail) || label + ' sign-in failed');
                if (data.status === 'requires_2fa') {
                    showSecondStep(data);
                } else if (data.user) {
                    await finishLogin(data.user, !!data.totp_enrol_required);
                } else {
                    throw new Error(label + ' sign-in succeeded but user details are missing.');
                }
            } catch (err) {
                showToast(err.message);
            } finally {
                btn.disabled = false;
            }
        });
    });

    // Sign in with OIDC: the portal returns the URL of the provider and the browser goes there. The
    // provider sends it back to the portal, which leaves one of the fixed #oidc-... flags in the
    // address; nothing the provider says is ever shown or put in the page.
    const oidcBtn = document.getElementById('oidc-login-btn');
    const OIDC_ERRORS = {
        'oidc-state': 'The sign-in could not be matched to this browser. Try again.',
        'oidc-denied': 'The provider did not approve the sign-in.',
        'oidc-token': 'The provider sign-in could not be verified.',
        'oidc-unavailable': 'The provider is not reachable. Try again in a moment.'
    };
    if (oidcBtn) {
        fetch('/api/v1/auth/providers').then(parseApiJson).then(p => {
            oidcBtn.hidden = !(p && p.oidc === true);
            if (p && p.oidc === true && typeof p.oidc_name === 'string' && p.oidc_name) {
                oidcBtn.textContent = 'Sign in with ' + p.oidc_name;
            }
        }).catch(() => { oidcBtn.hidden = true; });
        oidcBtn.addEventListener('click', async () => {
            oidcBtn.disabled = true;
            try {
                const res = await fetch('/api/v1/auth/oidc/start', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ purpose: 'login' })
                });
                const data = await parseApiJson(res);
                if (!res.ok) throw new Error((data && data.detail) || 'Sign-in failed');
                if (!data || typeof data.auth_url !== 'string' || data.auth_url.indexOf('https://') !== 0) {
                    throw new Error('The provider address is not usable.');
                }
                window.location.assign(data.auth_url);
            } catch (err) {
                oidcBtn.disabled = false;
                showToast(err.message);
            }
        });
    }
    async function handleOidcReturn() {
        const flag = (location.hash || '').replace('#', '');
        if (flag.indexOf('oidc-') !== 0) return;
        history.replaceState(null, '', location.pathname + location.search);
        if (OIDC_ERRORS[flag]) { showToast(OIDC_ERRORS[flag]); return; }
        if (flag !== 'oidc-done') return;
        try {
            const res = await fetch('/api/v1/auth/oidc/complete', { method: 'POST' });
            const data = await parseApiJson(res);
            if (!res.ok) throw new Error((data && data.detail) || 'Sign-in failed');
            if (data.status === 'linked') {
                if (window.currentUser) window.currentUser.auth_provider = 'oidc';
                showToast('Account linked.');
                location.hash = '#account';
            } else if (data.status === 'requires_2fa') {
                showSecondStep(data);
            } else if (data.user) {
                await finishLogin(data.user, !!data.totp_enrol_required);
            } else {
                throw new Error('Sign-in succeeded but user details are missing.');
            }
        } catch (err) {
            showToast(err.message);
        }
    }
    sessionChecked.then(handleOidcReturn);

    const forgotLink = document.getElementById('forgot-password-link');
    if (forgotLink) {
        forgotLink.addEventListener('click', (e) => {
            e.preventDefault();
            openForgotPasswordModal();
        });
    }
});

function openForgotPasswordModal() {
    const modal = document.createElement('div');
    modal.id = 'forgot-password-modal';
    modal.className = 'shelf-dialog';
    
    modal.innerHTML = `
        <div class="section-card" style="width: 100%; max-width: 400px; padding: 2rem; border: 1px solid var(--border-color); text-align: left; box-shadow: none;">
            <h3 style="margin-top: 0; margin-bottom: 1.25rem; font-size: 1.3rem; display: flex; align-items: center; gap: 8px;">🔑 Reset User Password</h3>
            
            <form id="forgot-username-form">
                <div style="margin-bottom: 1.25rem;">
                    <label style="font-size: 0.78rem; font-weight: 600; color: var(--text-secondary); display: block; margin-bottom: 6px;">Enter your Username</label>
                    <input type="text" id="fp-username" required class="search-input" placeholder="e.g. jdoe" style="width: 100%; padding: 8px 12px; font-size: 0.88rem; border: 1px solid var(--border-color); color: var(--text-primary);">
                </div>
                <div style="display: flex; gap: 12px; justify-content: flex-end;">
                    <button type="button" id="fp-close-btn" class="btn btn-secondary" style="padding: 8px 18px; font-size: 0.85rem;">Cancel</button>
                    <button type="submit" class="btn btn-primary" style="padding: 8px 22px; font-size: 0.85rem;">Send Verification Code</button>
                </div>
            </form>
        </div>
    `;

    document.body.appendChild(modal);

    modal.querySelector('#fp-close-btn').onclick = () => modal.remove();
    
    modal.querySelector('#forgot-username-form').onsubmit = async (e) => {
        e.preventDefault();
        const username = modal.querySelector('#fp-username').value.trim();
        if (!username) return;

        try {
            const res = await fetch('/api/v1/auth/forgot-password', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ username })
            });

            if (!res.ok) {
                const data = await parseApiJson(res);
                throw new Error(data.detail || 'Failed to request reset');
            }

            const data = await parseApiJson(res);
            transitionToVerifyReset(modal, username, data.temp_token);
        } catch (err) {
            showToast(`Error: ${err.message}`);
        }
    };
}

function transitionToVerifyReset(modal, username, tempToken) {
    const card = modal.querySelector('.section-card');
    card.innerHTML = `
        <h3 style="margin-top: 0; margin-bottom: 1.25rem; font-size: 1.3rem; display: flex; align-items: center; gap: 8px;">🔑 Reset User Password</h3>
        <p style="font-size: 0.82rem; color: var(--text-secondary); margin-bottom: 1.25rem;">
            If this account has an email or phone number on file, a verification code was sent to it. Enter the code and your new password below. The code expires in 10 minutes. No code? Ask an administrator to reset your password.
        </p>
        
        <form id="forgot-verify-form">
            <div style="margin-bottom: 12px;">
                <label style="font-size: 0.78rem; font-weight: 600; color: var(--text-secondary); display: block; margin-bottom: 4px;">Verification Code</label>
                <input type="text" id="fv-code" class="search-input" placeholder="e.g. 123456" style="width: 100%; padding: 8px 12px; font-size: 0.88rem; border: 1px solid var(--border-color); color: var(--text-primary);">
            </div>
            
            <div style="margin-bottom: 1.25rem;">
                <label style="font-size: 0.78rem; font-weight: 600; color: var(--text-secondary); display: block; margin-bottom: 4px;">New Password</label>
                <div style="position: relative; display: flex; align-items: center;">
                    <input type="password" id="fv-password" required class="search-input" placeholder="••••••••" style="width: 100%; padding: 8px 12px; padding-right: 2.5rem; font-size: 0.88rem; border: 1px solid var(--border-color); color: var(--text-primary);">
                    <button type="button" onclick="window.togglePasswordVisibility('fv-password', this)" style="position: absolute; right: 8px; background: none; border: none; color: var(--text-secondary); cursor: pointer; padding: 4px; font-size: 1rem; line-height: 1; display: flex; align-items: center; outline: none;">👁️</button>
                </div>
            </div>
            
            <div style="display: flex; gap: 12px; justify-content: flex-end;">
                <button type="button" id="fv-cancel-btn" class="btn btn-secondary" style="padding: 8px 18px; font-size: 0.85rem;">Cancel</button>
                <button type="submit" class="btn btn-primary" style="padding: 8px 22px; font-size: 0.85rem;">Reset Password</button>
            </div>
        </form>
    `;

    card.querySelector('#fv-cancel-btn').onclick = () => modal.remove();

    card.querySelector('#forgot-verify-form').onsubmit = async (e) => {
        e.preventDefault();
        const code = card.querySelector('#fv-code').value.trim();
        const newPassword = card.querySelector('#fv-password').value;

        try {
            const res = await fetch('/api/v1/auth/reset-password', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ temp_token: tempToken, code, new_password: newPassword })
            });

            if (!res.ok) {
                const data = await parseApiJson(res);
                throw new Error(data.detail || 'Failed to reset password');
            }

            showToast('Your password has been successfully reset! You can now log in.');
            modal.remove();
        } catch (err) {
            showToast(`Error: ${err.message}`);
        }
    };
}

window.togglePasswordVisibility = function(inputId, buttonEl) {
    const input = document.getElementById(inputId);
    if (!input) return;
    if (input.type === 'password') {
        input.type = 'text';
        buttonEl.textContent = '🙈';
        buttonEl.setAttribute('aria-label', 'Hide password');
    } else {
        input.type = 'password';
        buttonEl.textContent = '👁️';
        buttonEl.setAttribute('aria-label', 'Show password');
    }
};

window.openAuthModal = openAuthModal;
