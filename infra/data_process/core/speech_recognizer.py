"""
语音识别核心 - 基于 Whisper 本地模型
支持：Whisper / 云ASR / 模拟模式
"""
import asyncio
import tempfile
import os
from typing import Dict, Any, Optional
from utils.logger import setup_logger

logger = setup_logger("speech_recognizer")


class SpeechRecognizer:
    """语音识别器"""

# @link:block FnInfraDataProcessCoreSpeechRecognizerInit_5fc805 = Structure
    def __init__(
        self,
        model_name: str = "base",
        language: str = "auto",
        use_local: bool = True
    ):
        """
        初始化语音识别器
        
        Args:
            model_name: Whisper模型大小 (tiny/base/small/medium/large)
            language: 语言代码，auto为自动检测
            use_local: 是否使用本地Whisper
        """
        self.model_name = model_name
        self.language = language
        self.use_local = use_local
        self.model: Any = None
        self._initialized = False

# @link:block FnInfraDataProcessCoreSpeechRecognizerInitialize_e5164a = Structure
    async def initialize(self):
        """初始化模型"""
        if self._initialized:
            return
        
        if not self.use_local:
            raise ValueError("当前仅支持本地Whisper模型，请设置 use_local=True")
        
        await self._load_whisper()
        
        self._initialized = True
        logger.info(f"语音识别器初始化完成 (模型: {self.model_name})")

# @link:block FnInfraDataProcessCoreSpeechRecognizerLoadWhisper_084558 = Structure
    async def _load_whisper(self):
        """加载本地Whisper模型（放线程池执行，避免阻塞事件循环）"""
        import asyncio
        try:
            import whisper
            self.model = await asyncio.to_thread(whisper.load_model, self.model_name)
            logger.info(f"Whisper模型加载成功: {self.model_name}")
        except ImportError:
            raise ImportError(
                "Whisper未安装。请运行 'pip install openai-whisper' 安装语音识别依赖"
            )


# @link:block FnInfraDataProcessCoreSpeechRecognizerRecognize_4bc88f = Structure
    async def recognize(
        self,
        audio_data: bytes,
        language: Optional[str] = None,
        task: str = "transcribe"
    ) -> Dict[str, Any]:
        """
        识别语音
        
        Args:
            audio_data: 音频字节数据
            language: 语言（可选）
            task: transcribe 或 translate
        
        Returns:
            识别结果
        """
        if not self._initialized:
            await self.initialize()
        
        lang = language or self.language
        
        if self.model is not None:
            return await self._recognize_with_whisper(audio_data, lang, task)
        else:
            return await self._recognize_mock(audio_data)

# @link:block FnInfraDataProcessCoreSpeechRecognizerRecognizeWithWhisper_040819 = Structure
    async def _recognize_with_whisper(
        self,
        audio_data: bytes,
        language: str,
        task: str
    ) -> Dict[str, Any]:
        """使用Whisper识别"""
        with tempfile.NamedTemporaryFile(delete=False, suffix=".wav") as f:
            f.write(audio_data)
            temp_path = f.name
        
        import asyncio
        try:
            result = await asyncio.to_thread(
                self.model.transcribe,
                temp_path,
                language=None if language == "auto" else language,
                task=task,
                fp16=False,
            )
            
            return {
                "text": result["text"].strip(),
                "language": result.get("language", language),
                "confidence": self._calculate_confidence(result),
                "segments": [
                    {
                        "start": seg["start"],
                        "end": seg["end"],
                        "text": seg["text"].strip()
                    }
                    for seg in result.get("segments", [])
                ],
                "duration": result.get("segments", [{}])[-1].get("end", 0) if result.get("segments") else 0
            }
        finally:
            os.unlink(temp_path)

# @link:block FnInfraDataProcessCoreSpeechRecognizerRecognizeMock_2f5167 = Structure
    async def _recognize_mock(self, audio_data: bytes) -> Dict[str, Any]:
        """模拟识别（用于测试）"""
        await asyncio.sleep(0.1)
        return {
            "text": "[模拟识别结果] 这是一段测试语音",
            "language": "zh",
            "confidence": 0.95,
            "duration": 2.5
        }

# @link:block FnInfraDataProcessCoreSpeechRecognizerCalculateConfidence_3bec0e = Structure
    def _calculate_confidence(self, result: Dict) -> float:
        """计算置信度"""
        segments = result.get("segments", [])
        if not segments:
            return 0.0
        
        avg_prob = sum(s.get("avg_logprob", -1) for s in segments) / len(segments)
        confidence = min(1.0, max(0.0, (avg_prob + 1) / 2 + 0.5))
        return round(confidence, 3)

# @link:block FnInfraDataProcessCoreSpeechRecognizerRecognizeFile_c9320f = Structure
    async def recognize_file(
        self,
        file_path: str,
        language: Optional[str] = None
    ) -> Dict[str, Any]:
        """识别音频文件"""
        with open(file_path, "rb") as f:
            audio_data = f.read()
        return await self.recognize(audio_data, language)

# @link:block FnInfraDataProcessCoreSpeechRecognizerRecognizeBase64_9c7183 = Structure
    async def recognize_base64(
        self,
        audio_b64: str,
        language: Optional[str] = None
    ) -> Dict[str, Any]:
        """识别Base64编码的音频"""
        import base64
        audio_data = base64.b64decode(audio_b64)
        return await self.recognize(audio_data, language)

# @link:block FnInfraDataProcessCoreSpeechRecognizerRecognizeStream_7f501b = Structure
    async def recognize_stream(self, audio_stream):
        """流式语音识别"""
        buffer = b""
        async for chunk in audio_stream:
            buffer += chunk
            if len(buffer) > 0:
                yield await self.recognize(buffer)
                buffer = b""

# @link:block FnInfraDataProcessCoreSpeechRecognizerClose_194804 = Structure
    async def close(self):
        """关闭模型"""
        if self.model is not None:
            del self.model
            self.model = None
        self._initialized = False


_default_recognizer: Optional[SpeechRecognizer] = None


# @link:block FnInfraDataProcessCoreSpeechRecognizerGetDefaultRecognizer_a14776 = Structure
async def get_default_recognizer() -> SpeechRecognizer:
    """获取默认识别器单例"""
    global _default_recognizer
    if _default_recognizer is None:
        _default_recognizer = SpeechRecognizer()
        await _default_recognizer.initialize()
    return _default_recognizer


# @link:block Cloud_STT_Emit = Emit
def transcribe_with_api(audio_bytes: bytes, language: str = "zh",
                        sample_rate: int = 16000) -> str:
    """云端 STT（OpenAI 兼容 /audio/transcriptions）——PCM→WAV→POST

    配置：PERCEPTION_VOICE_BACKEND=api 时使用；key/url/model 从 settings 读取。
    返回识别文本；失败返回空串（调用方回退本地或忽略）。
    """
    try:
        import io
        import wave
        import requests
        from config.settings import settings
        url = getattr(settings, "PERCEPTION_VOICE_API_URL", "") \
            or "https://api.openai.com/v1/audio/transcriptions"
        key = getattr(settings, "PERCEPTION_VOICE_API_KEY", "") \
            or (getattr(settings, "OPENAI_API_KEY", "") if url == "https://api.openai.com/v1/audio/transcriptions" else "")
        model = getattr(settings, "PERCEPTION_VOICE_API_MODEL", "") or "whisper-1"
        if not key:
            logger.warning("STT 云端 API 未配置 Key，请设置 PERCEPTION_VOICE_API_KEY")
            return ""
        buf = io.BytesIO()
        with wave.open(buf, "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(sample_rate)
            w.writeframes(audio_bytes)
        files = {"file": ("audio.wav", buf.getvalue(), "audio/wav")}
        data = {"model": model}
        if language and language != "auto":
            data["language"] = language
        resp = requests.post(
            url,
            headers={"Authorization": f"Bearer {key}"},
            files=files, data=data, timeout=30,
        )
        resp.raise_for_status()
        return (resp.json().get("text") or "").strip()
    except Exception as e:
        logger.warning(f"云端 STT 识别失败: {e}")
        return ""
