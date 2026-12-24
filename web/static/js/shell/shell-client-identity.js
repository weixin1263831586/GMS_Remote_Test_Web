        // ==================== 客户端信息 ====================
        let clientInfo = { ip: 'unknown', username: 'unknown' };

        // 更新客户端显示
        function updateClientDisplay() {
            const identityEl = document.getElementById('client-identity');
            const deviceHostInput = document.getElementById('device-host');

            if (!identityEl) return;

            // 只有当用户名有效时才显示 username@ip
            if (clientInfo.username && clientInfo.username !== 'unknown') {
                const display = `${clientInfo.username}@${clientInfo.ip}`;
                identityEl.textContent = display;
                window.gmsWritePrivateStorage?.('gms_client_identity_paint', display, true);

                // 更新设备主机输入框
                if (deviceHostInput) {
                    deviceHostInput.value = display;
                    deviceHostInput.placeholder = "设备主机";
                }
            } else {
                // 只显示IP
                identityEl.textContent = clientInfo.ip || '检测中...';
                // 设备主机保持为空或显示占位符
                if (deviceHostInput) {
                    deviceHostInput.value = '';
                    deviceHostInput.placeholder = '等待客户端识别...';
                }
            }
        }

        // 初始化客户端信息
        async function initClientInfo() {
            try {
                // 获取IP
                const ipResp = await window.GmsApi.requestRaw('/api/users/current');
                const ipData = await ipResp.json();
                clientInfo.ip = ipData.ip;

                const storageKey = `gms_username_${clientInfo.ip}`;
                const savedUser = localStorage.getItem(storageKey);
                const username = [ipData.username, savedUser].find(value => value && value !== 'guest' && value !== 'unknown');
                if (username) {
                    clientInfo.username = username;
                    localStorage.setItem(storageKey, username);
                    updateClientDisplay();
                    return;
                }
                updateClientDisplay();
                if (typeof state !== 'undefined' && !state.usernameDetectShown) {
                    state.usernameDetectShown = true;
                    showUsernameDetectModal(clientInfo.ip);
                }

            } catch (e) {
                console.error('[ClientInfo]', e);
            }
        }

        // F5 刷新首帧即恢复已确认的客户端标识与设备主机，避免“自动检测中...”/“等待客户端识别...”闪跳。
        (function restoreClientIdentityPaint() {
            const cachedDisplay = window.gmsReadPrivateStorage?.('gms_client_identity_paint', true);
            if (!cachedDisplay) return;
            const identityEl = document.getElementById('client-identity');
            const deviceHostInput = document.getElementById('device-host');
            if (identityEl) identityEl.textContent = cachedDisplay;
            if (deviceHostInput) {
                deviceHostInput.value = cachedDisplay;
                deviceHostInput.placeholder = '设备主机';
            }
        })();

