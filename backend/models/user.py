from pydantic import BaseModel
from typing import Optional
from datetime import datetime


class OtpSendRequest(BaseModel):
    """Ask the backend to SMS a sign-in code."""
    phone: str                        # Saudi mobile, e.g. +9665XXXXXXXX
    lang: Optional[str] = None        # SMS language ('en' | 'ar')


class OtpVerifyRequest(BaseModel):
    """Exchange an SMS code for a Firebase custom token."""
    phone: str
    code: str


class PhoneVerifyRequest(BaseModel):
    """Sent after the app signs in to Firebase (phone OTP or custom token)."""
    id_token: str           # Firebase ID token from client
    full_name: Optional[str] = None   # Required only for new users (register)
    lang: Optional[str] = None        # Preferred language ('en' | 'ar')


class UserUpdate(BaseModel):
    """Update a customer's profile or FCM token."""
    fcm_token: Optional[str] = None
    full_name: Optional[str] = None
    lang: Optional[str] = None        # Preferred language ('en' | 'ar')


class UserResponse(BaseModel):
    """Returned to the client."""
    id: str
    phone: Optional[str] = None
    full_name: str
    fcm_token: Optional[str] = None
    lang: Optional[str] = None
    created_at: Optional[datetime] = None


class AdminPhoneVerify(BaseModel):
    """Staff login via Firebase phone OTP (single whitelisted number)."""
    id_token: str           # Firebase ID token from client
