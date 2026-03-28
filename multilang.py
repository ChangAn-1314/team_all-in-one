from selenium.webdriver.common.by import By


class MultiLangSelector:
    def __init__(self):
        self.texts = {
            "de": {
                "continue": "Weiter",
                "sign_up_with_builder_id": "Mit Builder-ID anmelden",
            },
            "ja": {
                "continue": "続行",
                "sign_up_with_builder_id": "Builder IDでサインアップ",
            },
            "en": {
                "continue": "Continue",
                "sign_up_with_builder_id": "Sign up with Builder ID",
            },
        }

    def get_all_text_variations(self, key):
        variations = []
        for _, lang_texts in self.texts.items():
            text = lang_texts.get(key)
            if text and text not in variations:
                variations.append(text)
        return variations

    def get_button_xpath(self, key):
        variations = self.get_all_text_variations(key)
        if not variations:
            return "//button"
        conditions = [f"contains(., '{text}')" for text in variations]
        return f"//button[{' or '.join(conditions)}]"

    def get_text_xpath(self, key):
        variations = self.get_all_text_variations(key)
        if not variations:
            return "//*"
        conditions = [f"contains(., '{text}')" for text in variations]
        return f"//*[{' or '.join(conditions)}]"

    def get_by_xpath(self, key, element_type="button"):
        if element_type == "button":
            xpath = self.get_button_xpath(key)
        else:
            xpath = self.get_text_xpath(key)
        return (By.XPATH, xpath)


lang_selector = MultiLangSelector()
