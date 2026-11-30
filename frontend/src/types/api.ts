export type OrgRole = "admin" | "reviewer" | "viewer";

export interface UserResponse {
  id: string;
  email: string;
  full_name: string;
  is_active: boolean;
  created_at: string;
}

export interface AuthResponse {
  user: UserResponse;
  active_organization_id: string | null;
}

export interface OrganizationResponse {
  id: string;
  name: string;
  slug: string;
  created_at: string;
  role: OrgRole | null;
}

export interface MemberResponse {
  id: string;
  user_id: string;
  email: string;
  full_name: string;
  role: OrgRole;
  created_at: string;
}

export interface AuditEventResponse {
  id: string;
  organization_id: string;
  actor_user_id: string | null;
  action: string;
  resource_type: string;
  resource_id: string | null;
  metadata_json: Record<string, unknown>;
  created_at: string;
}

export interface MessageResponse {
  message: string;
}

export interface ApiErrorPayload {
  error: {
    code: string;
    message: string;
    request_id?: string | null;
  };
}
