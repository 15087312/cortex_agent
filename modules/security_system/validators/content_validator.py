# @link:block ContentValidator_Guard = Guard
"""
内容合规校验器 - L1级
"""
from typing import Tuple, List

# 默认敏感词 — 默认留空，避免误杀正常对话与提示词调试；运行时可通过 add_keyword()/remove_keyword() 动态调整
_DEFAULT_SENSITIVE_KEYWORDS = []


class ContentValidator:
# @link:block FnModulesSecuritySystemValidatorsContentValidatorInit_68f1bc = Structure
    def __init__(self):
        self.sensitive_keywords: List[str] = list(_DEFAULT_SENSITIVE_KEYWORDS)
        self.min_length = 1
        self.max_length = 50000

# @link:block FnModulesSecuritySystemValidatorsContentValidatorValidate_c41d54 = Structure
    def validate(self, content: str) -> Tuple[bool, str]:
        if not content or len(content.strip()) < self.min_length:
            return False, "[L1内容拦截] 内容为空"
        
        if len(content) > self.max_length:
            return False, f"[L1内容拦截] 内容超长({len(content)}>{self.max_length})"
        
        content_lower = content.lower()
        for keyword in self.sensitive_keywords:
            if keyword.lower() in content_lower:
                return False, f"[L1内容拦截] 检测到敏感词「{keyword}」"
        
        return True, content

# @link:block FnModulesSecuritySystemValidatorsContentValidatorAddKeyword_86cf43 = Structure
    def add_keyword(self, keyword: str) -> None:
        if keyword not in self.sensitive_keywords:
            self.sensitive_keywords.append(keyword)

# @link:block FnModulesSecuritySystemValidatorsContentValidatorRemoveKeyword_1b7a68 = Structure
    def remove_keyword(self, keyword: str) -> None:
        if keyword in self.sensitive_keywords:
            self.sensitive_keywords.remove(keyword)

# @link:block FnModulesSecuritySystemValidatorsContentValidatorGetKeywords_4ea72a = Structure
    def get_keywords(self) -> List[str]:
        return self.sensitive_keywords.copy()
