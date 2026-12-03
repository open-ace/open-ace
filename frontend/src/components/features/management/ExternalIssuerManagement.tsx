/**
 * ExternalIssuerManagement Component - External identity issuer management page
 *
 * Issue #3500: Provide external issuer policy management UI/API
 *
 * Features:
 * - Issuer list with enabled status, providers, and models count
 * - Add/Edit/Delete issuer dialog
 * - Allowed models management
 * - Identity mappings management
 */

import React, { useState } from 'react';
import {
  useExternalIssuers,
  useCreateExternalIssuer,
  useUpdateExternalIssuer,
  useDeleteExternalIssuer,
  useUpdateExternalIssuerModels,
  useExternalIdentityMappings,
  useCreateExternalIdentityMapping,
  useDeleteExternalIdentityMapping,
  usePageRefresh,
  useLanguage,
} from '@/hooks';
import { createMatcherConfig } from '@/utils';
import { t } from '@/i18n';
import type { Language } from '@/types';
import {
  Button,
  Modal,
  TextInput,
  Loading,
  Error,
  EmptyState,
  Badge,
  PageRefreshControl,
  Switch,
} from '@/components/common';
import type {
  ExternalIssuer,
  ExternalIdentityMapping,
  CreateExternalIssuerRequest,
  UpdateExternalIssuerRequest,
  CreateExternalIdentityMappingRequest,
} from '@/api';

/**
 * External Issuer Form Props
 */
interface IssuerFormProps {
  issuer?: ExternalIssuer;
  onSubmit: (data: CreateExternalIssuerRequest | UpdateExternalIssuerRequest) => void;
  onCancel: () => void;
  isEdit: boolean;
  language: Language;
}

/**
 * External Issuer Form Component
 */
const IssuerForm: React.FC<IssuerFormProps> = ({
  issuer,
  onSubmit,
  onCancel,
  isEdit,
  language,
}) => {
  const [formData, setFormData] = useState<
    CreateExternalIssuerRequest | UpdateExternalIssuerRequest
  >(
    issuer
      ? {
          audience: issuer.audience,
          allowed_providers: issuer.allowed_providers,
          allowed_models: issuer.allowed_models,
          max_ttl_seconds: issuer.max_ttl_seconds,
          enabled: issuer.enabled,
        }
      : {
          issuer_id: '',
          audience: '',
          secret: '',
          allowed_providers: [],
          allowed_models: [],
          max_ttl_seconds: 900,
          enabled: true,
        }
  );

  const [providersText, setProvidersText] = useState(issuer?.allowed_providers?.join(', ') ?? '');
  const [modelsText, setModelsText] = useState(issuer?.allowed_models?.join(', ') ?? '');

  const handleSubmit = (e: React.FormEvent) => {
    e.preventDefault();
    const data = {
      ...formData,
      allowed_providers: providersText
        .split(',')
        .map((s) => s.trim())
        .filter(Boolean),
      allowed_models: modelsText
        .split(',')
        .map((s) => s.trim())
        .filter(Boolean),
    };
    onSubmit(data);
  };

  return (
    <form onSubmit={handleSubmit}>
      <div className="modal-body">
        {!isEdit && (
          <div className="mb-3">
            <label className="form-label">
              {t('issuerId', language)} <span className="text-danger">*</span>
            </label>
            <TextInput
              value={(formData as CreateExternalIssuerRequest).issuer_id ?? ''}
              onChange={(value) =>
                setFormData({ ...formData, issuer_id: value } as CreateExternalIssuerRequest)
              }
              placeholder={t('issuerIdPlaceholder', language)}
              required
            />
          </div>
        )}

        <div className="mb-3">
          <label className="form-label">
            {t('audience', language)} <span className="text-danger">*</span>
          </label>
          <TextInput
            value={formData.audience ?? ''}
            onChange={(value) => setFormData({ ...formData, audience: value })}
            placeholder={t('audiencePlaceholder', language)}
            required
          />
        </div>

        {!isEdit && (
          <div className="mb-3">
            <label className="form-label">
              {t('secret', language)} <span className="text-danger">*</span>
            </label>
            <TextInput
              type="password"
              value={(formData as CreateExternalIssuerRequest).secret ?? ''}
              onChange={(value) =>
                setFormData({ ...formData, secret: value } as CreateExternalIssuerRequest)
              }
              placeholder={t('secretPlaceholder', language)}
              required
            />
            <small className="form-text text-muted">{t('secretHelp', language)}</small>
          </div>
        )}

        {isEdit && (
          <div className="mb-3">
            <label className="form-label">{t('rotateSecret', language)}</label>
            <TextInput
              type="password"
              value={(formData as UpdateExternalIssuerRequest).secret ?? ''}
              onChange={(value) =>
                setFormData({ ...formData, secret: value } as UpdateExternalIssuerRequest)
              }
              placeholder={t('rotateSecretPlaceholder', language)}
            />
            <small className="form-text text-muted">{t('secretHelp', language)}</small>
          </div>
        )}

        <div className="mb-3">
          <label className="form-label">{t('allowedProviders', language)}</label>
          <TextInput
            value={providersText}
            onChange={setProvidersText}
            placeholder={t('allowedProvidersPlaceholder', language)}
          />
          <small className="form-text text-muted">{t('commaSeparated', language)}</small>
        </div>

        <div className="mb-3">
          <label className="form-label">{t('allowedModels', language)}</label>
          <TextInput
            value={modelsText}
            onChange={setModelsText}
            placeholder={t('allowedModelsPlaceholder', language)}
          />
          <small className="form-text text-muted">{t('commaSeparated', language)}</small>
        </div>

        <div className="mb-3">
          <label className="form-label">{t('maxTtlSeconds', language)}</label>
          <TextInput
            type="number"
            value={String(formData.max_ttl_seconds ?? 900)}
            onChange={(value) =>
              setFormData({ ...formData, max_ttl_seconds: parseInt(value, 10) || 900 })
            }
          />
          <small className="form-text text-muted">{t('maxTtlHelp', language)}</small>
        </div>

        <div className="mb-3">
          <div className="form-check form-switch">
            <Switch
              checked={formData.enabled ?? false}
              onChange={(checked) => setFormData({ ...formData, enabled: checked })}
              label={t('enabled', language)}
            />
          </div>
        </div>
      </div>

      <div className="modal-footer">
        <Button variant="secondary" onClick={onCancel}>
          {t('cancel', language)}
        </Button>
        <Button variant="primary" type="submit">
          {isEdit ? t('update', language) : t('create', language)}
        </Button>
      </div>
    </form>
  );
};

/**
 * Models Editor Props
 */
interface ModelsEditorProps {
  issuer: ExternalIssuer;
  onUpdate: (models: string[]) => void;
  onClose: () => void;
  language: Language;
}

/**
 * Models Editor Component - Inline editing of allowed_models
 */
const ModelsEditor: React.FC<ModelsEditorProps> = ({ issuer, onUpdate, onClose, language }) => {
  const [models, setModels] = useState<string[]>(issuer.allowed_models ?? []);
  const [newModel, setNewModel] = useState('');

  const handleAddModel = () => {
    if (newModel.trim() && !models.includes(newModel.trim())) {
      setModels([...models, newModel.trim()]);
      setNewModel('');
    }
  };

  const handleRemoveModel = (model: string) => {
    setModels(models.filter((m) => m !== model));
  };

  const handleSave = () => {
    onUpdate(models);
    onClose();
  };

  return (
    <Modal isOpen={true} onClose={onClose} title={t('editModels', language)}>
      <div className="modal-body">
        <div className="mb-3">
          <label className="form-label">{t('addModel', language)}</label>
          <div className="input-group">
            <TextInput
              value={newModel}
              onChange={setNewModel}
              placeholder={t('modelNamePlaceholder', language)}
              onKeyDown={(e) => {
                if (e.key === 'Enter') {
                  e.preventDefault();
                  handleAddModel();
                }
              }}
            />
            <Button variant="outline-primary" onClick={handleAddModel}>
              <i className="bi bi-plus-lg" />
            </Button>
          </div>
        </div>

        <div className="mb-3">
          <label className="form-label">{t('currentModels', language)}</label>
          {models.length === 0 ? (
            <EmptyState icon="bi-inbox" title={t('noModels', language)} />
          ) : (
            <div className="d-flex flex-wrap gap-2">
              {models.map((model) => (
                <Badge key={model} variant="primary" className="d-flex align-items-center gap-1">
                  {model}
                  <button
                    type="button"
                    className="btn-close btn-close-white"
                    style={{ fontSize: '0.6em' }}
                    onClick={() => handleRemoveModel(model)}
                    aria-label={t('remove', language)}
                  />
                </Badge>
              ))}
            </div>
          )}
        </div>
      </div>

      <div className="modal-footer">
        <Button variant="secondary" onClick={onClose}>
          {t('cancel', language)}
        </Button>
        <Button variant="primary" onClick={handleSave}>
          {t('save', language)}
        </Button>
      </div>
    </Modal>
  );
};

/**
 * Mapping Form Props
 */
interface MappingFormProps {
  issuerId: string;
  onSubmit: (data: CreateExternalIdentityMappingRequest) => void;
  onCancel: () => void;
  language: Language;
}

/**
 * Mapping Form Component
 */
const MappingForm: React.FC<MappingFormProps> = ({ issuerId, onSubmit, onCancel, language }) => {
  const [formData, setFormData] = useState<CreateExternalIdentityMappingRequest>({
    issuer_id: issuerId,
    external_org: '',
    external_user: '',
    external_login: '',
    tenant_id: 0,
    user_id: 0,
  });

  const handleSubmit = (e: React.FormEvent) => {
    e.preventDefault();
    onSubmit(formData);
  };

  return (
    <form onSubmit={handleSubmit}>
      <div className="modal-body">
        <div className="mb-3">
          <label className="form-label">{t('externalOrg', language)}</label>
          <TextInput
            value={formData.external_org}
            onChange={(value) => setFormData({ ...formData, external_org: value })}
            required
          />
        </div>
        <div className="mb-3">
          <label className="form-label">{t('externalUser', language)}</label>
          <TextInput
            value={formData.external_user}
            onChange={(value) => setFormData({ ...formData, external_user: value })}
            required
          />
        </div>
        <div className="mb-3">
          <label className="form-label">{t('externalLogin', language)}</label>
          <TextInput
            value={formData.external_login}
            onChange={(value) => setFormData({ ...formData, external_login: value })}
            required
          />
        </div>
        <div className="mb-3">
          <label className="form-label">{t('tenantId', language)}</label>
          <TextInput
            type="number"
            value={String(formData.tenant_id)}
            onChange={(value) => setFormData({ ...formData, tenant_id: parseInt(value, 10) || 0 })}
            required
          />
        </div>
        <div className="mb-3">
          <label className="form-label">{t('userId', language)}</label>
          <TextInput
            type="number"
            value={String(formData.user_id)}
            onChange={(value) => setFormData({ ...formData, user_id: parseInt(value, 10) || 0 })}
            required
          />
        </div>
      </div>
      <div className="modal-footer">
        <Button variant="secondary" onClick={onCancel}>
          {t('cancel', language)}
        </Button>
        <Button variant="primary" type="submit">
          {t('create', language)}
        </Button>
      </div>
    </form>
  );
};

/**
 * Main External Issuer Management Component
 */
export const ExternalIssuerManagement: React.FC = () => {
  const language = useLanguage();
  const [showIssuerModal, setShowIssuerModal] = useState(false);
  const [showModelsEditor, setShowModelsEditor] = useState(false);
  const [showMappingModal, setShowMappingModal] = useState(false);
  const [selectedIssuer, setSelectedIssuer] = useState<ExternalIssuer | null>(null);
  const [isEdit, setIsEdit] = useState(false);

  // Hooks
  const { data: issuersData, isLoading, error } = useExternalIssuers();
  const pageRefresh = usePageRefresh({
    page: '/manage/settings/external-issuers',
    refreshKey: createMatcherConfig([['external-issuers']], 'prefix'),
    interval: 0,
    enabled: false,
  });
  const { data: mappingsData } = useExternalIdentityMappings(selectedIssuer?.issuer_id);
  const createIssuer = useCreateExternalIssuer();
  const updateIssuer = useUpdateExternalIssuer();
  const deleteIssuer = useDeleteExternalIssuer();
  const updateModels = useUpdateExternalIssuerModels();
  const createMapping = useCreateExternalIdentityMapping();
  const deleteMapping = useDeleteExternalIdentityMapping();

  const issuers = issuersData?.issuers ?? [];
  const mappings = mappingsData?.mappings ?? [];

  // Handlers
  const handleCreateIssuer = () => {
    setSelectedIssuer(null);
    setIsEdit(false);
    setShowIssuerModal(true);
  };

  const handleEditIssuer = (issuer: ExternalIssuer) => {
    setSelectedIssuer(issuer);
    setIsEdit(true);
    setShowIssuerModal(true);
  };

  const handleDeleteIssuer = async (issuer: ExternalIssuer) => {
    if (window.confirm(t('confirmDeleteIssuer', language))) {
      await deleteIssuer.mutateAsync(issuer.id);
      if (selectedIssuer?.id === issuer.id) {
        setSelectedIssuer(null);
      }
    }
  };

  const handleIssuerSubmit = async (
    data: CreateExternalIssuerRequest | UpdateExternalIssuerRequest
  ) => {
    if (isEdit && selectedIssuer) {
      await updateIssuer.mutateAsync({ issuerPk: selectedIssuer.id, data });
    } else {
      await createIssuer.mutateAsync(data as CreateExternalIssuerRequest);
    }
    setShowIssuerModal(false);
  };

  const handleEditModels = (issuer: ExternalIssuer) => {
    setSelectedIssuer(issuer);
    setShowModelsEditor(true);
  };

  const handleUpdateModels = async (models: string[]) => {
    if (selectedIssuer) {
      await updateModels.mutateAsync({ issuerPk: selectedIssuer.id, allowedModels: models });
    }
  };

  const handleAddMapping = (issuer: ExternalIssuer) => {
    setSelectedIssuer(issuer);
    setShowMappingModal(true);
  };

  const handleDeleteMapping = async (mapping: ExternalIdentityMapping) => {
    if (window.confirm(t('confirmDeleteMapping', language))) {
      await deleteMapping.mutateAsync(mapping.id);
    }
  };

  const handleMappingSubmit = async (data: CreateExternalIdentityMappingRequest) => {
    await createMapping.mutateAsync(data);
    setShowMappingModal(false);
  };

  if (isLoading) {
    return <Loading />;
  }

  if (error) {
    return <Error message={error.message} />;
  }

  return (
    <div className="container-fluid py-4">
      <div className="d-flex justify-content-between align-items-center mb-4">
        <h2>{t('externalIssuerManagement', language)}</h2>
        <div className="d-flex gap-2">
          <PageRefreshControl
            refresh={pageRefresh}
            compact={true}
            showAutoRefreshToggle={false}
            showIntervalSelector={false}
            showLastRefreshTime={true}
          />
          <Button variant="primary" onClick={handleCreateIssuer}>
            <i className="bi bi-plus-lg me-1" />
            {t('addIssuer', language)}
          </Button>
        </div>
      </div>

      {issuers.length === 0 ? (
        <EmptyState
          icon="bi-key"
          title={t('noIssuers', language)}
          description={t('noIssuersMessage', language)}
          action={
            <Button variant="primary" onClick={handleCreateIssuer}>
              {t('addIssuer', language)}
            </Button>
          }
        />
      ) : (
        <div className="table-responsive">
          <table className="table table-hover">
            <thead>
              <tr>
                <th>{t('issuerId', language)}</th>
                <th>{t('audience', language)}</th>
                <th>{t('providers', language)}</th>
                <th>{t('models', language)}</th>
                <th>{t('maxTtl', language)}</th>
                <th>{t('status', language)}</th>
                <th>{t('actions', language)}</th>
              </tr>
            </thead>
            <tbody>
              {issuers.map((issuer) => (
                <tr key={issuer.id}>
                  <td>
                    <code>{issuer.issuer_id}</code>
                  </td>
                  <td>
                    <code>{issuer.audience}</code>
                  </td>
                  <td>
                    <Badge variant="info">{issuer.allowed_providers?.length ?? 0}</Badge>
                  </td>
                  <td>
                    <Badge variant="primary">{issuer.allowed_models?.length ?? 0}</Badge>
                  </td>
                  <td>{issuer.max_ttl_seconds}s</td>
                  <td>
                    <Badge variant={issuer.enabled ? 'success' : 'secondary'}>
                      {issuer.enabled ? t('enabled', language) : t('disabled', language)}
                    </Badge>
                  </td>
                  <td>
                    <div className="btn-group btn-group-sm">
                      <Button
                        variant="outline-primary"
                        onClick={() => handleEditModels(issuer)}
                        title={t('editModels', language)}
                      >
                        <i className="bi bi-list-ul" />
                      </Button>
                      <Button
                        variant="outline-info"
                        onClick={() => handleAddMapping(issuer)}
                        title={t('addMapping', language)}
                      >
                        <i className="bi bi-person-plus" />
                      </Button>
                      <Button
                        variant="outline-secondary"
                        onClick={() => handleEditIssuer(issuer)}
                        title={t('edit', language)}
                      >
                        <i className="bi bi-pencil" />
                      </Button>
                      <Button
                        variant="outline-danger"
                        onClick={() => handleDeleteIssuer(issuer)}
                        title={t('delete', language)}
                      >
                        <i className="bi bi-trash" />
                      </Button>
                    </div>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}

      {/* Identity Mappings */}
      {selectedIssuer && (
        <div className="mt-4">
          <h4 className="d-flex justify-content-between align-items-center">
            <span>
              {t('mappings', language)} · <code>{selectedIssuer.issuer_id}</code>
            </span>
            <Button variant="outline-primary" onClick={() => handleAddMapping(selectedIssuer)}>
              <i className="bi bi-plus-lg me-1" />
              {t('addMapping', language)}
            </Button>
          </h4>
          {mappings.length === 0 ? (
            <EmptyState icon="bi-inbox" title={t('noMappings', language)} />
          ) : (
            <div className="table-responsive">
              <table className="table table-sm table-hover">
                <thead>
                  <tr>
                    <th>{t('externalOrg', language)}</th>
                    <th>{t('externalUser', language)}</th>
                    <th>{t('externalLogin', language)}</th>
                    <th>{t('tenantId', language)}</th>
                    <th>{t('userId', language)}</th>
                    <th>{t('actions', language)}</th>
                  </tr>
                </thead>
                <tbody>
                  {mappings.map((mapping) => (
                    <tr key={mapping.id}>
                      <td>{mapping.external_org}</td>
                      <td>{mapping.external_user}</td>
                      <td>{mapping.external_login}</td>
                      <td>{mapping.tenant_id}</td>
                      <td>{mapping.user_id}</td>
                      <td>
                        <Button
                          variant="outline-danger"
                          onClick={() => handleDeleteMapping(mapping)}
                          title={t('delete', language)}
                        >
                          <i className="bi bi-trash" />
                        </Button>
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </div>
      )}

      {/* Issuer Modal */}
      {showIssuerModal && (
        <Modal
          isOpen={true}
          onClose={() => setShowIssuerModal(false)}
          title={isEdit ? t('editIssuer', language) : t('addIssuer', language)}
        >
          <IssuerForm
            issuer={selectedIssuer ?? undefined}
            onSubmit={handleIssuerSubmit}
            onCancel={() => setShowIssuerModal(false)}
            isEdit={isEdit}
            language={language}
          />
        </Modal>
      )}

      {/* Models Editor Modal */}
      {showModelsEditor && selectedIssuer && (
        <ModelsEditor
          issuer={selectedIssuer}
          onUpdate={handleUpdateModels}
          onClose={() => setShowModelsEditor(false)}
          language={language}
        />
      )}

      {/* Mapping Modal */}
      {showMappingModal && selectedIssuer && (
        <Modal
          isOpen={true}
          onClose={() => setShowMappingModal(false)}
          title={t('addMapping', language)}
        >
          <MappingForm
            issuerId={selectedIssuer.issuer_id}
            onSubmit={handleMappingSubmit}
            onCancel={() => setShowMappingModal(false)}
            language={language}
          />
        </Modal>
      )}
    </div>
  );
};

export default ExternalIssuerManagement;
