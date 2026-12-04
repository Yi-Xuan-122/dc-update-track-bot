import discord
from discord import ui
import logging
from typing import TYPE_CHECKING
if TYPE_CHECKING:
    pass
logger = logging.getLogger(__name__)

class summary_check_view(ui.View):
    def __init__(self):
        super().__init__(timeout=60)
        self.value = None

    @ui.button(label="✅Yes", style=discord.ButtonStyle.success, custom_id="summary_yes") # yes
    async def summary_yes(self, interaction: discord.Interaction, button: ui.Button):
        # 按钮必须先确认交互；真正的原消息更新由等待中的命令流程完成。
        await interaction.response.defer()
        self.value = True
        self.stop()

    @ui.button(label="❌No", style=discord.ButtonStyle.danger, custom_id="summary_no")
    async def summary_no(self, interaction: discord.Interaction, button: ui.Button):
        await interaction.response.defer()
        self.value = False
        self.stop()

    async def on_timeout(self):
        self.value = None
        self.stop()
