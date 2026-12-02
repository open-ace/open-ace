# Active Directory / LDAP Configuration — Active Directory / LDAP 配置

[English](#english) | [中文](#中文)

---

## English

This guide covers three approaches to integrate Open ACE with Active Directory (AD) or other LDAP directories.

### Quick Reference

| Method | Use Case | Features |
|--------|----------|----------|
| ADFS SAML | Existing ADFS infrastructure | SSO with existing ADFS, certificate-based trust |
| Entra ID OIDC | Cloud-first environments | Modern OIDC flow, automatic token refresh |
| LDAP Direct | Pure on-prem AD, no federation | Direct bind, group-to-role mapping, directory sync |

### Option 1: ADFS SAML Configuration

Configure ADFS as a SAML 2.0 IdP. See [SSO_CONFIG.md](SSO_CONFIG.md) for detailed SAML configuration.

### Option 2: Microsoft Entra ID (Azure AD) OIDC

For cloud-first environments using Microsoft Entra ID:

```json
POST /api/sso/providers
{
  "name": "microsoft",
  "provider_type": "oidc",
  "client_id": "your-entra-client-id",
  "client_secret": "your-entra-client-secret",
  "redirect_uri": "https://your-openace-domain/api/sso/callback/microsoft",
  "predefined": true
}
```

### Option 3: LDAP Direct Configuration

For pure on-prem AD environments without federation services.

#### Register LDAP Provider

```json
POST /api/sso/providers
{
  "name": "corporate-ad",
  "provider_type": "ldap",
  "client_secret": "your-bind-password",
  "extra_params": {
    "server_url": "ldaps://ad.your-company.com",
    "base_dn": "dc=your-company,dc=com",
    "bind_dn": "cn=openace-service,ou=Service Accounts,dc=your-company,dc=com",
    "username_attr": "sAMAccountName",
    "use_ssl": true,
    "verify_cert": true,
    "default_tenant_id": 1,
    "group_mappings": [
      {
        "group_dn": "cn=Admins,ou=Groups,dc=your-company,dc=com",
        "target_type": "role",
        "target_value": "tenant_admin",
        "priority": 100
      }
    ]
  }
}
```

#### Key Parameters

| Parameter | Required | Description |
|-----------|----------|-------------|
| `server_url` | Yes | LDAP server URL (`ldap://` or `ldaps://`) |
| `base_dn` | Yes | Base DN for user searches |
| `bind_dn` | Recommended | Service account DN for searches |
| `bind_password` | If bind_dn set | Stored in `client_secret` (encrypted) |
| `username_attr` | No | Attribute for username (default: `sAMAccountName`) |
| `use_ssl` | No | Use SSL/TLS (default: true for `ldaps://`) |
| `verify_cert` | No | Verify server certificate (default: true) |
| `default_tenant_id` | Recommended | Target tenant for new users |

#### Test Connection

```bash
curl -X POST /api/sso/providers/corporate-ad/test
```

#### LDAP Login

```bash
POST /api/auth/ldap/login
{
  "username": "jsmith",
  "password": "user-password"
}
```

### LDAP Directory Sync

Enable automatic synchronization of users and groups:

```json
{
  "extra_params": {
    "org_sync_enabled": true,
    "org_sync_tenant_id": 1,
    "org_sync_interval_minutes": 60,
    "user_base_dn": "ou=Users,dc=your-company,dc=com",
    "group_base_dn": "ou=Groups,dc=your-company,dc=com"
  }
}
```

Manual sync:

```bash
POST /api/admin/ldap/corporate-ad/sync
```

### Security Considerations

- Always use LDAPS in production to protect credentials
- Verify certificates to prevent MITM attacks
- Use dedicated service account with minimal read permissions
- Restrict network access to LDAP ports

---

## 中文

本指南介绍 Open ACE 与 Active Directory (AD) 或其他 LDAP 目录集成的三种方式。

### 快速参考

| 方式 | 适用场景 | 功能特性 |
|------|----------|----------|
| ADFS SAML | 已有 ADFS 基础设施 | 与现有 ADFS 实现 SSO，基于证书信任 |
| Entra ID OIDC | 云优先环境 | 现代 OIDC 流程，自动刷新令牌 |
| LDAP 直连 | 纯本地 AD，无联合服务 | 直接绑定、组到角色映射、目录同步 |

### 方式一：ADFS SAML 配置

将 ADFS 配置为 SAML 2.0 IdP。详细配置请参阅 [SSO_CONFIG.md](SSO_CONFIG.md)。

### 方式二：Microsoft Entra ID (Azure AD) OIDC

适用于使用 Microsoft Entra ID 的云优先环境：

```json
POST /api/sso/providers
{
  "name": "microsoft",
  "provider_type": "oidc",
  "client_id": "你的 Entra 客户端 ID",
  "client_secret": "你的 Entra 客户端密钥",
  "redirect_uri": "https://你的域名/api/sso/callback/microsoft",
  "predefined": true
}
```

### 方式三：LDAP 直连配置

适用于纯本地 AD 环境，无需联合服务。

#### 注册 LDAP Provider

```json
POST /api/sso/providers
{
  "name": "corporate-ad",
  "provider_type": "ldap",
  "client_secret": "绑定账户密码",
  "extra_params": {
    "server_url": "ldaps://ad.your-company.com",
    "base_dn": "dc=your-company,dc=com",
    "bind_dn": "cn=openace-service,ou=Service Accounts,dc=your-company,dc=com",
    "username_attr": "sAMAccountName",
    "use_ssl": true,
    "verify_cert": true,
    "default_tenant_id": 1,
    "group_mappings": [
      {
        "group_dn": "cn=Admins,ou=Groups,dc=your-company,dc=com",
        "target_type": "role",
        "target_value": "tenant_admin",
        "priority": 100
      }
    ]
  }
}
```

#### 主要参数

| 参数 | 必需 | 说明 |
|------|------|------|
| `server_url` | 是 | LDAP 服务器 URL (`ldap://` 或 `ldaps://`) |
| `base_dn` | 是 | 用户搜索的 Base DN |
| `bind_dn` | 推荐 | 用于搜索的服务账户 DN |
| `bind_password` | 如果设置了 bind_dn | 存储在 `client_secret`（加密） |
| `username_attr` | 否 | 用户名属性（默认：`sAMAccountName`） |
| `use_ssl` | 否 | 使用 SSL/TLS（`ldaps://` 默认为 true） |
| `verify_cert` | 否 | 验证服务器证书（默认为 true） |
| `default_tenant_id` | 推荐 | 新用户的目标租户 |

#### 测试连接

```bash
curl -X POST /api/sso/providers/corporate-ad/test
```

#### LDAP 登录

```bash
POST /api/auth/ldap/login
{
  "username": "zhangsan",
  "password": "用户密码"
}
```

### LDAP 目录同步

启用用户和组的自动同步：

```json
{
  "extra_params": {
    "org_sync_enabled": true,
    "org_sync_tenant_id": 1,
    "org_sync_interval_minutes": 60,
    "user_base_dn": "ou=Users,dc=your-company,dc=com",
    "group_base_dn": "ou=Groups,dc=your-company,dc=com"
  }
}
```

手动同步：

```bash
POST /api/admin/ldap/corporate-ad/sync
```

### 安全考虑

- 生产环境始终使用 LDAPS 以保护凭据
- 验证证书以防止中间人攻击
- 使用具有最小读取权限的专用服务账户
- 限制 LDAP 端口的网络访问
