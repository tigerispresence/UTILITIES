-- VHDL side of the mixed-language test: a VHDL top instantiating the Verilog module Mix_Sync
-- (component, lower/upper case names resolved case-insensitively) and a VHDL entity used from Verilog.
library ieee;
use ieee.std_logic_1164.all;

entity mix_vreg is
  generic (W : integer := 4);
  port (clk, rst_n : in std_logic; d : in std_logic_vector(W-1 downto 0); q : out std_logic_vector(W-1 downto 0));
end entity;

architecture rtl of mix_vreg is
begin
  process (clk, rst_n) begin
    if rst_n = '0' then q <= (others => '0');
    elsif rising_edge(clk) then q <= d;
    end if;
  end process;
end architecture;

library ieee;
use ieee.std_logic_1164.all;

entity mix_top is
  port (clk_a, clk_b, rst_n : in std_logic; din : in std_logic; dout : out std_logic;
        bus_i : in std_logic_vector(3 downto 0); bus_o : out std_logic_vector(3 downto 0));
end entity;

architecture rtl of mix_top is
  component mix_sync is
    generic (n : integer := 2);
    port (clk, rst_n, d : in std_logic; q : out std_logic);
  end component;
  signal launch : std_logic;
begin
  process (clk_a) begin
    if rising_edge(clk_a) then launch <= din; end if;
  end process;
  u_sync : mix_sync generic map (n => 3) port map (clk => clk_b, rst_n => rst_n, d => launch, q => dout);
  u_reg : entity work.mix_vreg generic map (W => 4) port map (clk_a, rst_n, bus_i, bus_o);
end architecture;
