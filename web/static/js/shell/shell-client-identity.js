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
                updateClientDisplay();

                const storageKey = `gms_username_${clientInfo.ip}`;
                const savedUser = localStorage.getItem(storageKey);
                const username = [ipData.username, savedUser].find(value => value && value !== 'guest' && value !== 'unknown');
                if (username) {
                    clientInfo.username = username;
                    localStorage.setItem(storageKey, username);
                    updateClientDisplay();
                    return;
                }
                if (typeof state !== 'undefined' && !state.usernameDetectShown) {
                    state.usernameDetectShown = true;
                    showUsernameDetectModal(clientInfo.ip);
                }

            } catch (e) {
                console.error('[ClientInfo]', e);
            }
        }

