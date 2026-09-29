import 'package:dio/dio.dart';
import 'package:firebase_auth/firebase_auth.dart';

/// Maps a failure from the backend OTP flow (/auth/otp/send, /auth/otp/verify,
/// then signInWithCustomToken) to a friendly bilingual message. The backend
/// reports failures as a machine-readable `detail` code.
String friendlyOtpError(
  Object e, {
  required bool isAr,
  required String fallbackEn,
  required String fallbackAr,
}) {
  if (e is FirebaseAuthException) {
    return friendlyAuthError(e,
        isAr: isAr, fallbackEn: fallbackEn, fallbackAr: fallbackAr);
  }
  if (e is! DioException) return isAr ? fallbackAr : fallbackEn;

  final response = e.response;
  if (response == null) {
    // Never reached the server: no connection or a timeout.
    return isAr
        ? 'لا يوجد اتصال بالإنترنت. تحقق من الشبكة وحاول مجدداً.'
        : 'No internet connection. Check your network and try again.';
  }
  final data = response.data;
  final detail = data is Map ? data['detail'] : null;
  switch (detail) {
    case 'INVALID_PHONE':
      return isAr
          ? 'رقم الجوال غير صحيح. أدخل رقم جوال سعودي يبدأ بـ 5.'
          : 'That phone number doesn\'t look right. Enter a Saudi mobile number starting with 5.';
    case 'TOO_MANY_REQUESTS':
      final seconds =
          int.tryParse(response.headers.value('retry-after') ?? '') ?? 60;
      if (seconds <= 60) {
        return isAr
            ? 'الرجاء الانتظار $seconds ثانية قبل طلب رمز جديد.'
            : 'Please wait $seconds seconds before requesting a new code.';
      }
      final minutes = (seconds / 60).ceil();
      return isAr
          ? 'محاولات كثيرة. حاول مجدداً بعد $minutes دقيقة.'
          : 'Too many attempts. Please try again in $minutes minutes.';
    case 'INVALID_CODE':
      return isAr
          ? 'الرمز الذي أدخلته غير صحيح. حاول مرة أخرى.'
          : 'The code you entered is incorrect. Please try again.';
    case 'CODE_EXPIRED':
      return isAr
          ? 'انتهت صلاحية الرمز. اطلب رمزاً جديداً.'
          : 'The code has expired. Please request a new one.';
    case 'TOO_MANY_ATTEMPTS':
      return isAr
          ? 'محاولات خاطئة كثيرة. اطلب رمزاً جديداً.'
          : 'Too many wrong attempts. Please request a new code.';
    case 'ACCOUNT_DISABLED':
      return isAr
          ? 'هذا الحساب موقوف. تواصل مع حمصة للمساعدة.'
          : 'This account has been disabled. Please contact Hamsa for help.';
    default:
      return isAr ? fallbackAr : fallbackEn;
  }
}

/// Maps FirebaseAuthException codes to friendly bilingual messages so the
/// UI never shows Firebase's raw English text or an error code.
/// [fallbackEn]/[fallbackAr] are shown for codes we don't recognize —
/// pass a message that fits the action the user was attempting.
String friendlyAuthError(
  FirebaseAuthException e, {
  required bool isAr,
  required String fallbackEn,
  required String fallbackAr,
}) {
  switch (e.code) {
    case 'invalid-phone-number':
    case 'missing-phone-number':
      return isAr
          ? 'رقم الجوال غير صحيح. تحقق من الرقم وحاول مرة أخرى.'
          : 'That phone number doesn\'t look right. Please check it and try again.';
    case 'too-many-requests':
    case 'quota-exceeded':
      return isAr
          ? 'محاولات كثيرة. الرجاء الانتظار قليلاً ثم المحاولة مجدداً.'
          : 'Too many attempts. Please wait a few minutes and try again.';
    case 'invalid-verification-code':
      return isAr
          ? 'الرمز الذي أدخلته غير صحيح. حاول مرة أخرى.'
          : 'The code you entered is incorrect. Please try again.';
    case 'session-expired':
    case 'code-expired':
      return isAr
          ? 'انتهت صلاحية الرمز. اطلب رمزاً جديداً.'
          : 'The code has expired. Please request a new one.';
    case 'network-request-failed':
      return isAr
          ? 'لا يوجد اتصال بالإنترنت. تحقق من الشبكة وحاول مجدداً.'
          : 'No internet connection. Check your network and try again.';
    default:
      return isAr ? fallbackAr : fallbackEn;
  }
}
